"""Options supplied by Home Assistant Supervisor."""

import json
from pathlib import Path

from fastapi import HTTPException

OPTIONS_PATH = Path("/data/options.json")


def read_options():
    try:
        return json.loads(OPTIONS_PATH.read_text())
    except (OSError, ValueError):
        raise HTTPException(503, "Add-on options unavailable") from None
