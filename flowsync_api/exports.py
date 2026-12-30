"""Permission-scoped ZIP export using an unlinked temporary stream.
No archive remains on the backend after completion or disconnect.
"""
import base64
import binascii
import hashlib
import hmac
import csv
import io
import json
import os
import sqlite3
import tempfile
from datetime import datetime, timedelta, timezone
from uuid import UUID, uuid4
from fastapi import APIRouter, HTTPException
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field
import pyzipper
from accounts import SignedIn, database
from business import require_reauth
from policies import timestamp
from settings import storage_settings

router = APIRouter(prefix='/api/v1', tags=['Exports'])
THAI = timezone(timedelta(hours=7))
DATASET_KINDS = frozenset({'work','inspection','batch','receipt','filter_change','calibration','repair','incident','report','stock_movement','command','notification','calibration_rate','inspection_round','recipe_version','audit'})


def json_default(value):
    return value.isoformat() if isinstance(value, datetime) else str(value)


def audit_record(event):
    links = [str(event['record_id'])] if event.get('record_id') else []
    after = event.get('after_value') or {}
    if isinstance(after, dict):
        if after.get('round_id'):
            links.append(str(after['round_id']))
        value=after.get('value')
        version = value.get('_version') if isinstance(value,dict) else None
        if version:
            links.append(str(version))
    return {'id': 'audit:' + str(event['id']), 'kind': 'audit',
            'user_id': event['actor_id'], 'actual_at': event['created_at'],
            'payload': {**event, 'links': links}}


def image_extension(raw):
    if raw.startswith(b'\x89PNG\r\n\x1a\n'):
        return 'png'
    if raw.startswith(b'\xff\xd8\xff'):
        return 'jpg'
    if raw.startswith(b'RIFF') and raw[8:12] == b'WEBP':
        return 'webp'
    return 'bin'


def _stream_rows(cursor, rows):
    """Write a JSON array from an iterator without retaining the array."""
    cursor.write('[')
    first = True
    for row in rows:
        if not first:
            cursor.write(',')
        cursor.write(json.dumps(row, ensure_ascii=False, default=json_default))
        first = False
    cursor.write(']')


def _csv_row(row):
    safe = {}
    columns = ['id', 'kind', 'user_id', 'actor', 'actual_at', 'created_at', 'updated_at',
               'version', 'cancelled', 'included_as_context', 'payload']
    for key in columns:
        value = row.get(key)
        if isinstance(value, (dict, list)):
            value = json.dumps(value, ensure_ascii=False, default=json_default)
        elif value is None:
            value = ''
        safe[key] = _csv_safe(value)
    return [safe[key] for key in columns]


def _csv_safe(value):
    if isinstance(value, str) and (value.lstrip().startswith(('=', '+', '-', '@'))
                                   or value.lstrip(' ').startswith(('\t', '\r'))):
        return "'" + value
    return value


def _db_rows(db, query, params=()):
    """Yield query rows through a server-side cursor with a bounded batch."""
    with db.cursor(name='flowsync_export_' + uuid4().hex) as cursor:
        cursor.itersize = 500
        cursor.execute(query, params)
        yield from cursor


def build_archive(records, audit, *, start=None, end=None, kinds=None, password=None,
                  extras=(), target=None, photo_loader=None):
    if kinds and any(kind not in DATASET_KINDS for kind in kinds):
        raise ValueError('Unknown export dataset')
    start_dt = datetime.fromisoformat(start).replace(tzinfo=THAI) if start else None
    end_dt = datetime.fromisoformat(end).replace(tzinfo=THAI) if end else None
    end_is_max = bool(end_dt and end_dt.date()==datetime.max.date())
    if end_dt:end_dt = datetime.max.replace(tzinfo=THAI) if end_is_max else end_dt + timedelta(days=1)
    memory = target is None
    output = io.BytesIO() if memory else target
    with tempfile.TemporaryDirectory(prefix='flowsync-export-') as scratch:
        index = sqlite3.connect(os.path.join(scratch, 'index.sqlite'))
        index.execute('PRAGMA temp_store=FILE')
        index.execute('PRAGMA cache_size=-2048')
        index.executescript('''
            CREATE TABLE rows (
                id TEXT PRIMARY KEY, kind TEXT NOT NULL, actual_at TEXT NOT NULL,
                base_json TEXT NOT NULL, payload_json TEXT NOT NULL,
                direct INTEGER NOT NULL DEFAULT 0, included INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE pending (id TEXT PRIMARY KEY);
            CREATE TABLE photos (
                seq INTEGER PRIMARY KEY AUTOINCREMENT, record_id TEXT, filename TEXT,
                source TEXT, sha256 TEXT, captured_at TEXT, attached_at TEXT,
                included_as_context INTEGER
            );
        ''')

        def put_row(row):
            value = {**row, 'payload': dict(row.get('payload') or {})}
            payload = value['payload']
            raw_links = payload.get('links', [])
            links = list(raw_links) if isinstance(raw_links, list) else []
            for key in ('round_id', 'previous_incident_id', 'last_inspection_id', 'recipe_version', 'conflict_archive_id'):
                if payload.get(key):
                    links.append(str(payload[key]))
            payload['links'] = list(dict.fromkeys(map(str, links)))
            row_id = str(value['id'])
            actual = value.get('actual_at') or value.get('created_at')
            base = {key: item for key, item in value.items() if key != 'payload'}
            index.execute('INSERT OR REPLACE INTO rows(id,kind,actual_at,base_json,payload_json) VALUES(?,?,?,?,?)',
                          (row_id, str(value['kind']), json_default(actual),
                           json.dumps(base, ensure_ascii=False, default=json_default),
                           json.dumps(payload, ensure_ascii=False, default=json_default)))

        for row in records:
            put_row(row)
        for event in audit:
            put_row(audit_record(event))
        for row in extras:
            put_row(row)

        # Preserve the reverse links from the audit/movement/rate ledger rows.
        for row_id, kind, payload_text in index.execute("SELECT id,kind,payload_json FROM rows WHERE kind IN ('audit','stock_movement','calibration_rate')"):
            payload = json.loads(payload_text)
            for parent_id in payload['links']:
                parent = index.execute('SELECT payload_json FROM rows WHERE id=?', (parent_id,)).fetchone()
                if parent:
                    parent_payload = json.loads(parent[0])
                    links = parent_payload.get('links', [])
                    parent_payload['links'] = list(dict.fromkeys([*links, row_id]))
                    index.execute('UPDATE rows SET payload_json=? WHERE id=?',
                                  (json.dumps(parent_payload, ensure_ascii=False, default=json_default), parent_id))

        for (row_id, kind, actual) in index.execute('SELECT id,kind,actual_at FROM rows'):
            if kinds and kind not in kinds:
                continue
            actual_at = timestamp(datetime.fromisoformat(actual))
            if start_dt and actual_at < start_dt:
                continue
            if end_dt and not (actual_at <= end_dt if end_is_max else actual_at < end_dt):
                continue
            index.execute('UPDATE rows SET direct=1 WHERE id=?', (row_id,))
            index.execute('INSERT OR IGNORE INTO pending(id) VALUES(?)', (row_id,))

        # Walk linked context through disk-backed queues and row storage.
        while True:
            next_row = index.execute('SELECT id FROM pending ORDER BY id LIMIT 1').fetchone()
            if not next_row:
                break
            row_id = next_row[0]
            index.execute('DELETE FROM pending WHERE id=?', (row_id,))
            row = index.execute('SELECT payload_json,included FROM rows WHERE id=?', (row_id,)).fetchone()
            if not row or row[1]:
                continue
            index.execute('UPDATE rows SET included=1 WHERE id=?', (row_id,))
            for link in json.loads(row[0]).get('links', []):
                if index.execute('SELECT 1 FROM rows WHERE id=?', (link,)).fetchone():
                    index.execute('INSERT OR IGNORE INTO pending(id) VALUES(?)', (link,))
        index.commit()

        with pyzipper.AESZipFile(output, 'w', compression=pyzipper.ZIP_DEFLATED) as archive:
            if password:
                archive.setpassword(password)
                archive.setencryption(pyzipper.WZ_AES, nbits=256)

            selected = index.execute('SELECT id,direct,base_json,payload_json FROM rows WHERE included=1 ORDER BY id')
            for rid, is_direct, base_text, payload_text in selected:
                base = json.loads(base_text)
                payload = json.loads(payload_text)
                images = photo_loader(rid) if photo_loader else payload.get('photos', [])
                for photo_index, photo in enumerate(images):
                    raw = base64.b64decode(photo['bytes'])
                    filename = f'photos/{rid}/{photo_index + 1}.{image_extension(raw)}'
                    archive.writestr(filename, raw)
                    index.execute('INSERT INTO photos(record_id,filename,source,sha256,captured_at,attached_at,included_as_context) VALUES(?,?,?,?,?,?,?)',
                                  (rid, filename, photo.get('source'), hashlib.sha256(raw).hexdigest(),
                                   json_default(photo.get('captured_at')) if photo.get('captured_at') is not None else None,
                                   json_default(photo.get('attached_at')) if photo.get('attached_at') is not None else None,
                                   int(not bool(is_direct))))
            index.commit()

            metadata_prefix = {'format': 'flowsync-history-v1',
                               'generated_at': datetime.now(timezone.utc).isoformat(),
                               'filter_timezone': 'Asia/Bangkok', 'start': start, 'end': end, 'kinds': kinds,
                               'notes': ['Linked context remains permission scoped.',
                                         'CSV text is formula-escaped; records.json retains original values.',
                                         'Decimal quantities serialize as exact strings.',
                                         'Unknown capture times and units remain null.']}
            with archive.open('metadata.json', 'w') as raw, io.TextIOWrapper(raw, encoding='utf-8') as stream:
                stream.write(json.dumps(metadata_prefix, ensure_ascii=False, default=json_default)[:-1])
                stream.write(',"context_record_ids":[')
                first = True
                for (rid,) in index.execute('SELECT id FROM rows WHERE included=1 AND direct=0 ORDER BY id'):
                    if not first:
                        stream.write(',')
                    stream.write(json.dumps(rid))
                    first = False
                stream.write('],"photos":[')
                first = True
                for photo in index.execute('SELECT record_id,filename,source,sha256,captured_at,attached_at,included_as_context FROM photos ORDER BY seq'):
                    if not first:
                        stream.write(',')
                    record_id, filename, source, digest, captured_at, attached_at, context = photo
                    stream.write(json.dumps({'record_id': record_id, 'filename': filename, 'source': source,
                                             'sha256': digest, 'captured_at': captured_at,
                                             'attached_at': attached_at, 'included_as_context': bool(context)},
                                            ensure_ascii=False))
                    first = False
                stream.write(']}')

            with archive.open('records.json', 'w') as raw, io.TextIOWrapper(raw, encoding='utf-8') as stream:
                rows = ({**json.loads(base), 'payload': {**json.loads(payload), 'photos': []},
                         'included_as_context': not bool(direct)}
                        for direct, base, payload in index.execute(
                            'SELECT direct,base_json,payload_json FROM rows WHERE included=1 ORDER BY id'))
                # Records historically contain no photo bytes, only metadata in photos.csv/metadata.json.
                def without_photo_field():
                    for row in rows:
                        row['payload'].pop('photos', None)
                        yield row
                _stream_rows(stream, without_photo_field())

            csv_kinds = set(kinds or DATASET_KINDS)
            csv_kinds.update(kind for (kind,) in index.execute('SELECT DISTINCT kind FROM rows WHERE included=1'))
            csv_kinds.add('audit')
            columns = ['id', 'kind', 'user_id', 'actor', 'actual_at', 'created_at', 'updated_at',
                       'version', 'cancelled', 'included_as_context', 'payload']
            for kind in sorted(csv_kinds):
                with archive.open(kind + '.csv', 'w') as raw, io.TextIOWrapper(raw, encoding='utf-8', newline='') as stream:
                    stream.write('\ufeff')
                    writer = csv.writer(stream)
                    writer.writerow(columns)
                    for direct, base_text, payload_text in index.execute(
                            'SELECT direct,base_json,payload_json FROM rows WHERE included=1 AND kind=? ORDER BY id', (kind,)):
                        base = json.loads(base_text)
                        payload = json.loads(payload_text)
                        payload.pop('photos', None)
                        row = {**base, 'payload': payload, 'included_as_context': not bool(direct)}
                        writer.writerow(_csv_row(row))

            photo_columns = ['record_id', 'filename', 'source', 'sha256', 'captured_at', 'attached_at', 'included_as_context']
            with archive.open('photos.csv', 'w') as raw, io.TextIOWrapper(raw, encoding='utf-8', newline='') as stream:
                stream.write('\ufeff')
                writer = csv.writer(stream)
                writer.writerow(photo_columns)
                for row in index.execute('SELECT record_id,filename,source,sha256,captured_at,attached_at,included_as_context FROM photos ORDER BY seq'):
                    writer.writerow([_csv_safe(value) for value in row])
        index.close()
    if memory:
        return output.getvalue()
    output.seek(0)
    return output


class EphemeralZipResponse(StreamingResponse):
    def __init__(self, archive):
        self.archive = archive
        def chunks():
            while data := archive.read(65536):
                yield data
        super().__init__(chunks(), media_type='application/zip', headers={
            'Content-Disposition': 'attachment; filename="flowsync-history.zip"',
            'Cache-Control': 'no-store', 'X-Content-Type-Options': 'nosniff'})

    async def __call__(self, scope, receive, send):
        try:
            await super().__call__(scope, receive, send)
        finally:
            self.archive.close()


class ExportRequest(BaseModel):
    start: str | None = Field(None, pattern=r'^\d{4}-\d{2}-\d{2}$')
    end: str | None = Field(None, pattern=r'^\d{4}-\d{2}-\d{2}$')
    kinds: list[str] = Field(default_factory=list, max_length=16)
    reauth_token: str | None = None


@router.post('/exports')
def export(body: ExportRequest, user: SignedIn):
    if any(kind not in DATASET_KINDS for kind in body.kinds):
        raise HTTPException(422, 'Unknown export dataset')
    try:
        if body.start:
            datetime.fromisoformat(body.start)
        if body.end:
            datetime.fromisoformat(body.end)
        if body.start and body.end and body.start > body.end:
            raise ValueError()
    except ValueError:
        raise HTTPException(422, 'Invalid date interval') from None
    archive = tempfile.TemporaryFile(mode='w+b')
    try:
        with database() as db:
            db.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY')
            password = None
            if user['role'] == 'admin':
                require_reauth(db, user, body.reauth_token or '')
                storage = storage_settings()
                encoded = storage['export_key_b64']
                try:
                    password = base64.b64decode(encoded, validate=True)
                    backup_encoded = storage['backup_key_b64']
                    backup_key = base64.b64decode(backup_encoded, validate=True) if backup_encoded else None
                    if len(password) < 32 or (backup_key is not None and hmac.compare_digest(password, backup_key)):
                        raise ValueError()
                except (ValueError, binascii.Error):
                    raise HTTPException(503, 'Separate export key and offline recovery copy must be configured and tested') from None
            member = user['role'] != 'admin'
            record_ids_sql = 'SELECT r.id FROM flowsync_app.records r JOIN flowsync_app.users u ON u.id=r.user_id'
            if member:
                record_ids_sql += " WHERE r.user_id=%s OR (r.kind='incident' AND EXISTS (SELECT 1 FROM flowsync_app.notification_outbox n WHERE n.incident_id=r.id AND n.recipient_id=%s))"
            records_sql = "SELECT r.id,r.kind,r.user_id,r.version,r.payload-'photos' AS payload,r.actual_at,r.created_at,r.updated_at,r.cancelled,u.email AS actor FROM flowsync_app.records r JOIN flowsync_app.users u ON u.id=r.user_id"
            if member:
                records_sql += " WHERE r.user_id=%s OR (r.kind='incident' AND EXISTS (SELECT 1 FROM flowsync_app.notification_outbox n WHERE n.incident_id=r.id AND n.recipient_id=%s))"
            record_params = (user['id'], user['id']) if member else ()
            records = _db_rows(db, records_sql, record_params)
            versions_sql = "SELECT * FROM flowsync_app.setting_versions WHERE key='recipes'" + (' AND updated_by=%s' if member else '')
            def recipe_versions():
                for version in _db_rows(db, versions_sql, (user['id'],) if member else ()):
                    yield {'id': version['id'], 'kind': 'recipe_version', 'user_id': version['updated_by'], 'actual_at': version['created_at'], 'payload': {'key': version['key'], 'value': version['value']}}
            rounds_sql = 'SELECT * FROM flowsync_app.inspection_rounds' + (' WHERE user_id=%s' if member else '')
            def inspection_rounds():
                for round in _db_rows(db, rounds_sql, (user['id'],) if member else ()):
                    yield {'id': round['id'], 'kind': 'inspection_round', 'user_id': round['user_id'], 'actual_at': round['created_at'], 'payload': {'group': round['point_group'], 'required_points': round['required_points']}}
            movements_sql = 'SELECT m.*,r.user_id,r.actual_at FROM flowsync_app.stock_movements m JOIN flowsync_app.records r ON r.id=m.id' + (' WHERE r.user_id=%s' if member else '')
            def stock_movements():
                for movement in _db_rows(db, movements_sql, (user['id'],) if member else ()):
                    yield {'id': 'stock:' + str(movement['id']), 'kind': 'stock_movement', 'user_id': movement['user_id'], 'actual_at': movement['actual_at'], 'payload': {**movement, 'links': [str(movement['id'])]}}
            command_sql='SELECT * FROM flowsync_app.commands'+(' WHERE user_id=%s' if user['role']!='admin' else '')
            def commands():
                for command in _db_rows(db, command_sql, (user['id'],) if user['role']!='admin' else ()):
                    yield {'id': f"command:{command['user_id']}:{command['request_id']}", 'kind': 'command', 'user_id': command['user_id'], 'actual_at': command['created_at'], 'payload': {**command, 'physical_result': 'not_confirmed_by_this_legacy_record'}}
            has_device_commands = db.execute("SELECT to_regclass('flowsync_app.device_commands') AS found").fetchone()['found']
            def device_commands():
                if not has_device_commands:
                    return
                sql = 'SELECT * FROM flowsync_app.device_commands' + (' WHERE user_id=%s' if member else '')
                for command in _db_rows(db, sql, (user['id'],) if member else ()):
                    yield {'id': 'device_command:' + str(command['id']), 'kind': 'device_command', 'user_id': command['user_id'], 'actual_at': command['created_at'], 'payload': {**command, 'physical_result': 'not_confirmed_by_switch_state'}}
            event_sql = 'SELECT * FROM flowsync_app.notification_outbox' + (' WHERE recipient_id=%s' if user['role'] != 'admin' else '')
            def notifications():
                for event in _db_rows(db, event_sql, (user['id'],) if user['role'] != 'admin' else ()):
                    yield {'id': 'notification:' + str(event['id']), 'kind': 'notification', 'user_id': event['recipient_id'], 'actual_at': event['created_at'], 'payload': {**event, 'links': [str(event['incident_id'])], 'device_delivery_verified': False}}
            rates_sql = 'SELECT * FROM flowsync_app.calibration_rates' + (' WHERE record_id IN (SELECT id FROM flowsync_app.records WHERE user_id=%s)' if member else '')
            def calibration_rates():
                for rate in _db_rows(db, rates_sql, (user['id'],) if member else ()):
                    yield {'id': 'rate:' + str(rate['id']), 'kind': 'calibration_rate', 'user_id': rate['approved_by'], 'actual_at': rate['approved_at'], 'payload': {**rate, 'links': [str(rate['record_id'])]}}
            extras = (row for source in (recipe_versions(), inspection_rounds(), stock_movements(), commands(), device_commands(), notifications(), calibration_rates()) for row in source)
            audit_sql = 'SELECT * FROM flowsync_app.audit'
            audit_params = ()
            if member:
                audit_sql += ' WHERE record_id IN (' + record_ids_sql + ') OR (record_id IS NULL AND actor_id=%s)'
                audit_params = (*record_params, user['id'])
            audit = _db_rows(db, audit_sql, audit_params)
            def load_photos(record_id):
                try:
                    record_uuid = UUID(record_id)
                except (TypeError, ValueError):
                    return []
                photo_sql = "SELECT r.payload->'photos' AS photos FROM flowsync_app.records r JOIN flowsync_app.users u ON u.id=r.user_id WHERE r.id=%s"
                params = (record_uuid,)
                if member:
                    photo_sql += " AND (r.user_id=%s OR (r.kind='incident' AND EXISTS (SELECT 1 FROM flowsync_app.notification_outbox n WHERE n.incident_id=r.id AND n.recipient_id=%s)))"
                    params = (record_uuid, user['id'], user['id'])
                row = db.execute(photo_sql, params).fetchone()
                return (row['photos'] or []) if row else []
            build_archive(records, audit, start=body.start, end=body.end, kinds=body.kinds,
                          password=password, extras=extras, target=archive, photo_loader=load_photos)
        return EphemeralZipResponse(archive)
    except Exception:
        archive.close()
        raise
