"""Explicit HTTPS browser origins shared by CORS and cookie-write checks."""

import ipaddress
import logging
import re
import os
from urllib.parse import urlsplit

from fastapi import HTTPException

from settings import read_options

logger = logging.getLogger("uvicorn.error")


def parse_origins(raw):
    if not isinstance(raw, str):
        return []
    result = []
    for item in raw.split(','):
        origin = item.strip()
        if not origin:
            continue
        try:
            parsed = urlsplit(origin)
            port = parsed.port
            host = parsed.hostname or ''
            if ':' in host:
                ipaddress.IPv6Address(host)
                canonical_host = f'[{host}]'
            else:
                labels = host.split('.')
                if any(not re.fullmatch(r'[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?', label) for label in labels):
                    raise ValueError('invalid hostname')
                canonical_host = host
            canonical = 'https://' + canonical_host + (f':{port}' if port and port != 443 else '')
            if (parsed.scheme != 'https' or not parsed.hostname or
                parsed.username is not None or parsed.password is not None or
                parsed.path or parsed.query or parsed.fragment or '*' in origin or
                origin != canonical or any(c.isspace() for c in origin) or
                (port is not None and not 1 <= port <= 65535)):
                raise ValueError('invalid HTTPS origin')
        except ValueError:
            logger.warning('Ignoring invalid configured web origin')
            continue
        if origin not in result:
            result.append(origin)
    return result


def configured_origins():
    try:
        options = read_options()
        configured = options.get('web_allowed_origins', '') if isinstance(options, dict) else ''
    except HTTPException:
        configured = ''
    # Preserve the development environment override; neither source is permissive by default.
    return parse_origins(','.join((configured if isinstance(configured, str) else '',
                                   os.getenv('FLOWSYNC_ALLOWED_ORIGINS', ''))))


def install_browser_cors(app):
    from fastapi.middleware.cors import CORSMiddleware

    app.add_middleware(
        CORSMiddleware, allow_origins=configured_origins(), allow_credentials=True,
        allow_methods=['GET', 'POST', 'PUT'],
        allow_headers=['Authorization', 'Content-Type', 'X-FlowSync-Reauth'],
    )
