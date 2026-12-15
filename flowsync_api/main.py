import json
import logging
import os
import re
from pathlib import Path
from typing import Literal
from uuid import UUID
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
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
app = FastAPI(
    title="FlowSync API",
    description="[Google Login](login) · นำ Bearer token ไปใช้กับปุ่ม Authorize",
    version="0.3.0",
    docs_url=None,
    redoc_url=None,
    servers=[{"url": "."}],
)
app.include_router(accounts_router)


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
        with psycopg.connect(
            host=options["db_host"],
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
    allowed = read_options().get("control_helper", "")
    if not re.fullmatch(r"input_boolean\.flowsync_[a-z0-9_]+", allowed):
        raise HTTPException(503, "Configure a dedicated input_boolean.flowsync_* helper")
    if entity_id != allowed:
        raise HTTPException(404, "Helper is not configured for FlowSync")
    key = (admin["id"], command.request_id)
    with database() as connection:
        record = connection.execute(
            """INSERT INTO flowsync_app.commands (user_id, request_id, entity_id, requested_state)
               VALUES (%s, %s, %s, %s)
               ON CONFLICT (user_id, request_id) DO NOTHING
               RETURNING request_id, entity_id, requested_state, outcome, observed_state, created_at""",
            (*key, entity_id, command.state),
        ).fetchone()
        if record is None:
            record = connection.execute(
                """SELECT request_id, entity_id, requested_state, outcome, observed_state, created_at
                   FROM flowsync_app.commands WHERE user_id = %s AND request_id = %s""",
                key,
            ).fetchone()
            if record["entity_id"] != entity_id or record["requested_state"] != command.state:
                raise HTTPException(409, "Request ID was already used for a different command")
            return record

    service = "turn_on" if command.state == "on" else "turn_off"
    observed = None
    try:
        ha_request(f"services/input_boolean/{service}", {"entity_id": entity_id})
        outcome = "accepted"
    except HTTPException:
        # The service might have executed before a response was lost.
        outcome = "unconfirmed"
    try:
        observed = ha_request(f"states/{entity_id}").get("state")
    except HTTPException:
        logger.warning("Could not read the helper state after the command")

    with database() as connection:
        return connection.execute(
            """UPDATE flowsync_app.commands SET outcome = %s, observed_state = %s
               WHERE user_id = %s AND request_id = %s
               RETURNING request_id, entity_id, requested_state, outcome, observed_state, created_at""",
            (outcome, observed, *key),
        ).fetchone()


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
