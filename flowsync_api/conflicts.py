"""Administrator reconciliation. Both candidates stay reviewable; no hardware IO."""
from datetime import datetime,timezone
from typing import Literal
from uuid import UUID,uuid5
import hashlib,json,base64
from fastapi import APIRouter,HTTPException
from pydantic import BaseModel,Field
from psycopg.types.json import Jsonb
from accounts import Admin,database
from business import RecordInput,clean_payload,movement,audit,fingerprint,require_reauth,PROTECTED_EVIDENCE_FIELDS

router=APIRouter(prefix='/api/v1/admin',tags=['Reviewed draft reconciliation'])
class Resolution(BaseModel):
    id:UUID
    left:RecordInput
    right:RecordInput
    original_actor_id:int
    right_actor_id:int|None=None
    decision:Literal['left','right','both']
    expected_version:int|None=Field(None,ge=1)
    reason:str=Field(min_length=1,max_length=2000)
    reauth_token:str

def apply_reviewed(db,body,owner,admin,existing,conflict_id,reason):
    raw={k:v for k,v in body.payload.items() if k not in PROTECTED_EVIDENCE_FIELDS};raw.pop('measurement_session',None)
    if existing:
        originals=existing['payload'].get('photos',[])
        present={p.get('bytes') for p in raw.get('photos',[])}
        raw['photos']=[p for p in originals if p.get('bytes') not in present]+raw.get('photos',[])
    body=body.model_copy(update={'payload':raw})
    if existing and existing['payload'].get('conflict_archive'):raise HTTPException(403,'Conflict review evidence cannot be reconciled or overwritten')
    if existing and existing['kind']!=body.kind:raise HTTPException(409,'Existing operation has another kind; retain both for review')
    if existing and body.kind=='work' and existing['payload'].get('workflow')!=body.payload.get('workflow'):raise HTTPException(409,'Existing work cannot change workflows during reconciliation')
    p=clean_payload(body,db,owner,existing=existing['payload'] if existing else None,existing_actual_at=existing['actual_at'] if existing else None)
    p.update(conflict_resolved_by=admin['id'],conflict_id=str(conflict_id))
    if body.kind=='work':p['assigned_to']=(existing['payload'].get('assigned_to') if existing else None) or owner['id']
    cancelled=p.get('status')=='cancelled'
    if existing:
        row=db.execute('UPDATE flowsync_app.records SET payload=%s,actual_at=%s,version=version+1,updated_at=now(),cancelled=%s WHERE id=%s RETURNING *',(Jsonb(p),body.actual_at,cancelled,body.id)).fetchone()
    else:
        row=db.execute('INSERT INTO flowsync_app.records(id,kind,user_id,payload,actual_at,request_hash,cancelled) VALUES(%s,%s,%s,%s,%s,%s,%s) RETURNING *',(body.id,body.kind,owner['id'],Jsonb(p),body.actual_at,fingerprint(body),cancelled)).fetchone()
    if body.kind=='work':
        if p.get('status')=='active':
            for resource in sorted(p['resources']):
                acquired=db.execute('INSERT INTO flowsync_app.resource_locks(resource,work_id) VALUES(%s,%s) ON CONFLICT DO NOTHING RETURNING work_id',(resource,body.id)).fetchone()
                if not acquired:
                    holder=db.execute('SELECT work_id FROM flowsync_app.resource_locks WHERE resource=%s',(resource,)).fetchone()
                    if holder['work_id']!=body.id:raise HTTPException(409,'Resource held by another work order')
        if p.get('status') in ('completed','cancelled') and p.get('normal_position_confirmed') is True and (p.get('evidence_count',0)>0 or p.get('evidence_exception')):db.execute('DELETE FROM flowsync_app.resource_locks WHERE work_id=%s',(body.id,))
    if body.kind=='calibration' and p.get('calibration_inputs_changed'):db.execute('UPDATE flowsync_app.calibration_rates SET suspended=true WHERE record_id=%s',(body.id,))
    movement(db,body.id,body.kind,p,cancelled)
    audit(db,admin,body.id,'conflict_record_applied',existing['payload'] if existing else None,p,reason)
    from inspections import process_inspection,record_inspection_triggers
    if body.kind=='inspection':process_inspection(db,body.id,p,body.actual_at,owner)
    record_inspection_triggers(db,body.id,body.kind,p,owner,row['version'])
    row.pop('request_hash',None)
    return row

@router.post('/draft-resolutions')
def resolve(body:Resolution,admin:Admin):
    if body.left.id!=body.right.id or body.left.kind!=body.right.kind:raise HTTPException(422,'Review candidates for the same operation and kind')
    if not body.reason.strip():raise HTTPException(422,'Review reason required')
    if any(item.payload.get('form_incomplete') for item in (body.left,body.right)):raise HTTPException(422,'Finish reviewing both raw forms before reconciliation')
    review_hash=hashlib.sha256(json.dumps({'left':body.left.model_dump(mode='json'),'right':body.right.model_dump(mode='json'),'actor':body.original_actor_id,'right_actor':body.right_actor_id,'decision':body.decision},sort_keys=True).encode()).hexdigest()
    with database() as db:
        require_reauth(db,admin,body.reauth_token)
        db.execute('SELECT pg_advisory_xact_lock(hashtext(%s))',(str(body.left.id),))
        previous=db.execute("SELECT after_value FROM flowsync_app.audit WHERE action='draft_conflict_resolved' AND after_value->>'conflict_id'=%s ORDER BY id DESC LIMIT 1",(str(body.id),)).fetchone()
        if previous:
            if previous['after_value']['review_hash']!=review_hash:raise HTTPException(409,'This review already has a different decision')
            return previous['after_value']
        existing=db.execute('SELECT * FROM flowsync_app.records WHERE id=%s FOR UPDATE',(body.left.id,)).fetchone()
        if existing and existing['payload'].get('conflict_archive'):raise HTTPException(403,'Conflict review evidence cannot be reconciled or overwritten')
        if (existing['version'] if existing else None)!=body.expected_version:raise HTTPException(409,'Central version changed; read it and review again')
        owners=[db.execute('SELECT id,email,active,role FROM flowsync_app.users WHERE id=%s',(actor,)).fetchone() for actor in (body.original_actor_id,body.right_actor_id or body.original_actor_id)]
        if not all(owners):raise HTTPException(422,'Original creators must be verified household accounts')
        # Validate both and materialize version-bound photo references before any write.
        candidates=[]
        for index,item in enumerate((body.left,body.right)):
            raw={k:v for k,v in item.payload.items() if k not in PROTECTED_EVIDENCE_FIELDS}
            photos=[]
            for photo in raw.get('photos',[]):
                if not isinstance(photo,dict):raise HTTPException(422,'Invalid evidence photo')
                if 'ref_index' in photo:
                    ref=photo['ref_index']
                    if not existing or type(ref) is not int or ref<0 or (not photo.get('sha256') and ref>=len(existing['payload'].get('photos',[]))):raise HTTPException(422,'Invalid version-bound photo reference')
                    originals=existing['payload']['photos']
                    if photo.get('sha256'):
                        matches=[p for p in originals if hashlib.sha256(base64.b64decode(p['bytes'])).hexdigest()==photo['sha256'] and all(p.get(key)==photo.get(key) for key in ('source','captured_at','attached_at'))]
                        if not matches:raise HTTPException(409,'Referenced photo changed or was deleted; review original evidence again')
                        photos.append(dict(matches[0]))
                    else:
                        if item.version!=existing['version']:raise HTTPException(409,'Old positional photo reference cannot identify current evidence')
                        photos.append(dict(originals[ref]))
                else:photos.append(dict(photo))
            raw['photos']=photos
            baseline={**existing['payload'],'photos':photos} if existing else None
            prepared=item.model_copy(update={'payload':raw})
            p=clean_payload(prepared,db,owners[index],existing=baseline,existing_actual_at=existing['actual_at'] if existing else None)
            candidates.append((item,p))
        chosen=[0,1] if body.decision=='both' else [0 if body.decision=='left' else 1]
        if existing and existing['user_id']!=owners[chosen[0]]['id']:raise HTTPException(409,'Selected creator differs from central provenance; do not overwrite the original creator')
        results=[]
        for position,index in enumerate(chosen):
            item=candidates[index][0].model_copy(update={'payload':candidates[index][1]})
            if position:
                item=item.model_copy(update={'id':uuid5(body.id,'second-reviewed-event')})
                if db.execute('SELECT 1 FROM flowsync_app.records WHERE id=%s',(item.id,)).fetchone():raise HTTPException(409,'Second event identity already exists')
            results.append(apply_reviewed(db,item,owners[index],admin,existing if position==0 else None,body.id,body.reason))
        # Preserve candidate values and rejected-only photos in a visible retention-reviewed record.
        photos=[];snapshots=[]
        kept={p.get('bytes'):(str(row['id']),i) for row in results for i,p in enumerate(row['payload'].get('photos',[]))}
        for candidate_index,(item,p) in enumerate(candidates):
            refs=[]
            for photo in p.get('photos',[]):
                if photo.get('bytes') in kept:
                    rid,index=kept[photo['bytes']];refs.append({'record_id':rid,'photo_index':index,'sha256':hashlib.sha256(__import__('base64').b64decode(photo['bytes'])).hexdigest()})
                else:
                    index=len(photos);photos.append(photo);refs.append({'archive_photo_index':index,'sha256':hashlib.sha256(__import__('base64').b64decode(photo['bytes'])).hexdigest()})
            snapshot=item.model_dump(mode='json');snapshot['payload']={k:v for k,v in snapshot['payload'].items() if k!='photos'};snapshot['photo_references']=refs;snapshot['original_actor_id']=owners[candidate_index]['id']
            for ref,photo in zip(refs,p.get('photos',[])):
                ref.update({key:photo.get(key) for key in ('source','captured_at','attached_at')})
            snapshots.append(snapshot)
        archive_id=uuid5(body.id,'review-evidence')
        prior_archives=[str(existing['payload']['conflict_archive_id'])] if existing and existing['payload'].get('conflict_archive_id') else []
        archive={'conflict_archive':True,'conflict_id':str(body.id),'conflict_resolved_by':admin['id'],'original_actor_id':owners[0]['id'],'candidate_actor_ids':[owner['id'] for owner in owners],'decision':body.decision,'candidates':snapshots,'photos':photos,'evidence_count':len(photos),'photo_group':'important','note':body.reason,'links':[str(row['id']) for row in results]+prior_archives}
        db.execute("INSERT INTO flowsync_app.records(id,kind,user_id,payload,actual_at,request_hash) VALUES(%s,'report',%s,%s,%s,%s)",(archive_id,admin['id'],Jsonb(archive),datetime.now(timezone.utc),'review:'+review_hash))
        for row in results:
            p={**row['payload'],'conflict_archive_id':str(archive_id)}
            db.execute('UPDATE flowsync_app.records SET payload=%s WHERE id=%s',(Jsonb(p),row['id']))
        result={'conflict_id':str(body.id),'review_hash':review_hash,'decision':body.decision,'record_ids':[str(row['id']) for row in results],'archive_id':str(archive_id),'reviewed_by':admin['id'],'device_command_sent':False}
        audit(db,admin,archive_id,'draft_conflict_resolved',None,result,body.reason)
    return result
