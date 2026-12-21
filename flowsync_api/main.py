import json
import asyncio
from contextlib import asynccontextmanager,suppress
import logging
import os
import re
from pathlib import Path
from typing import Literal
from uuid import UUID
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode
from urllib.request import Request, urlopen
from base64 import b64encode

import psycopg
from fastapi import FastAPI, HTTPException, Query
from fastapi import Request as APIRequest
from fastapi.openapi.docs import get_swagger_ui_html
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import BaseModel, ConfigDict

from accounts import Admin, SignedIn, database, router as accounts_router
from settings import read_options

logger = logging.getLogger("uvicorn.error")
@asynccontextmanager
async def lifespan(app):
    from backups import backup_loop
    task=asyncio.create_task(backup_loop())
    from notifications import push_loop
    push_task=asyncio.create_task(push_loop())
    from schedules import business_task_loop
    business_task=asyncio.create_task(business_task_loop())
    try:yield
    finally:
        task.cancel()
        push_task.cancel()
        business_task.cancel()
        with suppress(asyncio.CancelledError):await task
        with suppress(asyncio.CancelledError):await push_task
        with suppress(asyncio.CancelledError):await business_task

app = FastAPI(
    title="FlowSync API",
    lifespan=lifespan,
    description="[Google Login](login) · นำ Bearer token ไปใช้กับปุ่ม Authorize",
    version="0.4.0",
    docs_url=None,
    redoc_url=None,
    servers=[{"url": "."}],
)
from fastapi.middleware.cors import CORSMiddleware
allowed_origins=[origin.strip() for origin in os.getenv('FLOWSYNC_ALLOWED_ORIGINS','').split(',') if origin.strip()]
app.add_middleware(CORSMiddleware,allow_origins=allowed_origins,allow_credentials=True,allow_methods=['GET','POST','PUT'],allow_headers=['Authorization','Content-Type','X-FlowSync-Reauth'])
app.include_router(accounts_router)
from business import router as business_router
app.include_router(business_router)
from conflicts import router as conflicts_router
app.include_router(conflicts_router)
from exports import router as exports_router
app.include_router(exports_router)
from readings import router as readings_router
app.include_router(readings_router)
from tank_monitor import router as tank_monitor_router
app.include_router(tank_monitor_router)
from filter_meter import router as filter_meter_router
app.include_router(filter_meter_router)
from inspections import router as inspection_router
app.include_router(inspection_router)
from evidence import router as evidence_router
app.include_router(evidence_router)
from backups import router as backup_router
app.include_router(backup_router)
from notifications import router as notification_router
app.include_router(notification_router)
from calibrations import router as calibration_router
app.include_router(calibration_router)


@app.get("/docs", include_in_schema=False)
def swagger():
    return get_swagger_ui_html(
        openapi_url="openapi.json",
        title="FlowSync API",
    )


@app.get("/", include_in_schema=False)
def home(request: APIRequest):
    if "text/html" in request.headers.get("accept", ""):
        return swagger()
    return health()


@app.get("/healthz")
def health():
    try:
        options = read_options()
        host = options.get("db_host")
        if not isinstance(host, str) or not host.strip():
            logger.warning("PostgreSQL health check skipped: db_host is not configured")
            return JSONResponse(
                status_code=503,
                content={"api": "ok", "postgres": "unavailable", "reason": "db_host_missing"},
            )
        with psycopg.connect(
            host=host,
            port=options["db_port"],
            dbname=options["db_name"],
            user=options["db_user"],
            password=options["db_password"],
            connect_timeout=3,
            options="-c statement_timeout=3000",
        ) as connection:
            connection.execute("SELECT 1").fetchone()
    except (HTTPException, KeyError, psycopg.Error) as error:
        logger.warning("PostgreSQL health check failed (%s)", type(error).__name__)
        return JSONResponse(
            status_code=503,
            content={"api": "ok", "postgres": "unavailable"},
        )
    return {"api": "ok", "postgres": "ok"}


def sensor_options():
    options = read_options()
    if not re.fullmatch(r"(?:sensor|binary_sensor)\.[a-z0-9_]+", options.get("sensor_entity", "")):
        raise HTTPException(503, "Set sensor_entity to a sensor.* or binary_sensor.* entity ID")
    return options


def upstream_json(request, source):
    try:
        with urlopen(request, timeout=5) as response:
            payload = json.load(response)
    except HTTPError as error:
        logger.warning("%s returned HTTP %s", source, error.code)
        if source == "Home Assistant" and error.code == 404:
            raise HTTPException(404, "Configured HA sensor not found") from None
        raise HTTPException(502, f"{source} request failed") from None
    except (OSError, URLError, ValueError):
        logger.warning("%s request failed", source)
        raise HTTPException(502, f"{source} request failed") from None
    return payload


def ha_request(path, payload=None):
    if payload is not None or (path!="states" and not re.fullmatch(r"states/[a-z_]+\.[a-z0-9_]+",path)):
        raise HTTPException(423,"Home Assistant mutations are disabled in this development scope")
    token = os.getenv("SUPERVISOR_TOKEN")
    if not token:
        raise HTTPException(503, "Home Assistant Supervisor token unavailable")
    return upstream_json(
        Request(
            f"http://supervisor/core/api/{path}",
            data=json.dumps(payload).encode() if payload is not None else None,
            headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
        ),
        "Home Assistant",
    )


def ha_pump_history(entity_id, start_at, end_at):
    """Read only the history of a configured pump status binary sensor."""
    from datetime import datetime

    if not isinstance(entity_id, str) or not re.fullmatch(r'binary_sensor\.[a-z0-9_]+', entity_id):
        raise HTTPException(422, 'A validated binary sensor binding is required')
    if not isinstance(start_at, datetime) or not isinstance(end_at, datetime) or start_at.tzinfo is None or end_at.tzinfo is None or end_at <= start_at:
        raise HTTPException(422, 'A valid time window is required')
    token = os.getenv('SUPERVISOR_TOKEN')
    if not token:
        raise HTTPException(503, 'Home Assistant Supervisor token unavailable')
    query = urlencode({
        'filter_entity_id': entity_id,
        'end_time': end_at.isoformat(),
        'minimal_response': '1',
        'no_attributes': '1',
        'significant_changes_only': '0',
    })
    path = f'history/period/{quote(start_at.isoformat(), safe="")}?{query}'
    return upstream_json(
        Request(
            f'http://supervisor/core/api/{path}',
            headers={'Authorization': f'Bearer {token}', 'Content-Type': 'application/json'},
        ),
        'Home Assistant history',
    )


@app.get('/api/v1/admin/ha-entities',tags=['Read-only configuration'])
def ha_entities(admin:Admin):
    rows=ha_request('states')
    return {'entities':[{'entity_id':row['entity_id'],'name':row.get('attributes',{}).get('friendly_name',row['entity_id']),'unit':row.get('attributes',{}).get('unit_of_measurement'),'state':row.get('state')} for row in rows if isinstance(row,dict) and str(row.get('entity_id','')).split('.')[0] in {'sensor','binary_sensor'}],'read_only':True}

@app.get("/api/v1/overview", tags=["Sensors"])
def overview(user: SignedIn):
    entity = sensor_options()["sensor_entity"]
    state = ha_request(f"states/{entity}")
    return {
        "sensors": [{
            "id": entity,
            "entity_id": entity,
            "state": state["state"],
            "unit": state["attributes"].get("unit_of_measurement"),
            "observed_at": state["last_updated"],
            "available": state["state"] not in {"unknown", "unavailable"},
        }]
    }


@app.get("/api/v1/sensors/{sensor_id}/history", tags=["Sensors"])
def history(sensor_id: str, user: SignedIn, hours: int = Query(24, ge=1, le=24)):
    options = sensor_options()
    if sensor_id != options["sensor_entity"]:
        raise HTTPException(404, "Sensor not found")
    host = options.get("influx_host", "").strip()
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9.-]*", host):
        raise HTTPException(503, "Set influx_host to the InfluxDB add-on hostname")
    measurement = options.get("influx_measurement", "")
    username = options.get("influx_read_user")
    password = options.get("influx_read_password")
    if not measurement or not username or not password:
        raise HTTPException(503, "Set InfluxDB measurement and read credentials")
    quoted_measurement = measurement.replace("\\", "\\\\").replace('"', '\\"')
    domain, entity_tag = sensor_id.split(".", 1)
    query = (
        f'SELECT "value" FROM "autogen"."{quoted_measurement}" '
        f"WHERE \"domain\" = '{domain}' AND \"entity_id\" = '{entity_tag}' "
        f"AND time >= now() - {hours}h ORDER BY time DESC LIMIT 1001"
    )
    params = urlencode({"db": "flowsync_sensor", "q": query})
    credentials = b64encode(f"{username}:{password}".encode()).decode("ascii")
    payload = upstream_json(
        Request(
            f"http://{host}:8086/query?{params}",
            headers={"Authorization": f"Basic {credentials}"},
        ),
        "InfluxDB",
    )
    points = []
    for result in payload.get("results", []):
        if result.get("error"):
            logger.warning("InfluxDB query returned an error")
            raise HTTPException(502, "InfluxDB query failed")
        for series in result.get("series", []):
            columns = series["columns"]
            timestamp_index = columns.index("time")
            value_index = columns.index("value")
            points.extend(
                {"time": row[timestamp_index], "value": row[value_index]}
                for row in series["values"]
            )
    return {
        "id": sensor_id,
        "hours": hours,
        "truncated": len(points) > 1000,
        "points": list(reversed(points[:1000])),
    }


@app.get("/login", include_in_schema=False)
def login_page():
    return HTMLResponse(
        Path(__file__).with_name("login.html").read_text(),
        headers={"Cache-Control": "no-store"},
    )


@app.get("/api/v1/auth/config", tags=["Accounts"])
def login_config():
    return {"google_client_id": read_options().get("google_client_id", "")}


class HelperCommand(BaseModel):
    model_config = ConfigDict(extra="forbid")

    state: Literal["on", "off"]
    request_id: UUID
    confirm: Literal[True]


@app.post("/api/v1/helpers/{entity_id}/commands", tags=["Helper control"])
def send_helper_command(entity_id: str, command: HelperCommand, admin: Admin):
    raise HTTPException(423, "Real device commands are disabled in this development scope")



@app.get("/api/v1/admin/commands", tags=["Helper control"])
def command_log(admin: Admin, limit: int = Query(20, ge=1, le=100)):
    with database() as connection:
        return connection.execute(
            """SELECT c.request_id, u.email AS actor, c.entity_id, c.requested_state,
                      c.outcome, c.observed_state, c.created_at
               FROM flowsync_app.commands c JOIN flowsync_app.users u ON u.id = c.user_id
               ORDER BY c.created_at DESC LIMIT %s""",
            (limit,),
        ).fetchall()
