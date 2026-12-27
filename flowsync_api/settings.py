"""Options supplied by Home Assistant Supervisor."""

import json
import os
import re
from pathlib import Path

from fastapi import HTTPException

OPTIONS_PATH = Path("/data/options.json")
MOUNTINFO_PATH = Path("/proc/self/mountinfo")
NETWORK_FILESYSTEMS = {"cifs", "smb3", "nfs", "nfs4"}


def read_options():
    try:
        return json.loads(OPTIONS_PATH.read_text())
    except (OSError, ValueError):
        raise HTTPException(503, "Add-on options unavailable") from None


def storage_settings():
    """Backup/export settings as strings. An environment variable, even empty, wins.

    Contains keys: callers must never return or log this mapping.
    """
    try:
        options = read_options()
    except HTTPException:
        options = {}
    if not isinstance(options, dict):
        options = {}

    def pick(variable, option):
        override = os.getenv(variable)
        if override is not None:
            return override
        value = options.get(option)
        if isinstance(value, bool) or value in (None, 0):  # 0 means off in the options form
            return ''
        return str(value)

    return {
        'backup_dir': pick('FLOWSYNC_BACKUP_DIR', 'backup_dir'),
        'backup_key_b64': pick('FLOWSYNC_BACKUP_KEY_B64', 'backup_key_b64'),
        'backup_interval_seconds': pick('FLOWSYNC_BACKUP_INTERVAL_SECONDS', 'backup_interval_seconds'),
        'backup_keep_count': pick('FLOWSYNC_BACKUP_KEEP_COUNT', 'backup_keep_count'),
        'export_key_b64': pick('FLOWSYNC_EXPORT_KEY_B64', 'export_key_b64'),
        # Only the options form is held to network storage; the environment is a developer override.
        'network_storage_required': os.getenv('FLOWSYNC_BACKUP_DIR') is None,
    }


def on_network_storage(path):
    """True only when the path currently sits on a mounted SMB/NFS share.

    A disconnected share leaves an ordinary local folder behind, which must not
    silently receive backups.
    """
    path = Path(path)
    if not path.is_absolute():
        return False
    try:
        target = path.resolve()
        lines = MOUNTINFO_PATH.read_text().splitlines()
    except (OSError, RuntimeError):
        return False
    best, filesystem = -1, None
    for line in lines:
        fields, separator, tail = line.partition(' - ')
        fields, tail = fields.split(' '), tail.split(' ')
        if not separator or len(fields) < 5:
            continue
        mount = Path(re.sub(r'\\([0-7]{3})', lambda m: chr(int(m[1], 8)), fields[4]))
        # Later entries cover earlier ones at the same mount point.
        if target.is_relative_to(mount) and len(mount.parts) >= best:
            best, filesystem = len(mount.parts), tail[0]
    return filesystem in NETWORK_FILESYSTEMS
