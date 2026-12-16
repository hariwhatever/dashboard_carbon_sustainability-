"""Single-feeder AC telemetry, stored separately from DC and legacy AC readings."""

import os
import time
from secrets import compare_digest
from typing import Annotated, Literal

from fastapi import APIRouter, Header, HTTPException, Response
from psycopg.errors import InsufficientPrivilege, UndefinedTable
from pydantic import BaseModel, Field

from dc_telemetry import CEA_GRID_KG_CO2_PER_KWH, connect

router = APIRouter(prefix="/api/ac/selec")
SCHEMA = """
CREATE TABLE IF NOT EXISTS selec_ac_samples (
    device_id text NOT NULL,
    ts bigint NOT NULL,
    v double precision NOT NULL,
    i double precision NOT NULL,
    p double precision NOT NULL,
    e double precision NOT NULL,
    pf double precision NOT NULL,
    f double precision NOT NULL,
    PRIMARY KEY (device_id, ts)
)
"""
INSERT = """
INSERT INTO selec_ac_samples (device_id, ts, v, i, p, e, pf, f)
VALUES (%(device_id)s, %(ts)s, %(v)s, %(i)s, %(p)s, %(e)s, %(pf)s, %(f)s)
ON CONFLICT (device_id, ts) DO NOTHING
"""
SUMMARY = """
WITH ordered AS (
    SELECT *, e - lag(e) OVER (ORDER BY ts) AS delta
    FROM selec_ac_samples WHERE device_id = %s
), totals AS (
    SELECT min(ts) AS baseline_ts, sum(CASE WHEN delta >= 0 THEN delta ELSE 0 END) AS tracked_kwh,
           count(*) FILTER (WHERE delta < 0) AS counter_resets
    FROM ordered
)
SELECT ordered.*, totals.baseline_ts, totals.tracked_kwh, totals.counter_resets
FROM ordered CROSS JOIN totals ORDER BY ts DESC LIMIT 1
"""


class MeterSample(BaseModel):
    device_id: Literal["selec_room"]
    ts: Annotated[int, Field(gt=1700000000)]
    v: Annotated[float, Field(ge=0, le=300, allow_inf_nan=False)]
    i: Annotated[float, Field(ge=0, le=120, allow_inf_nan=False)]
    p: Annotated[float, Field(ge=-36000, le=36000, allow_inf_nan=False)]
    e: Annotated[float, Field(ge=0, allow_inf_nan=False)]
    pf: Annotated[float, Field(ge=-1, le=1, allow_inf_nan=False)]
    f: Annotated[float, Field(ge=45, le=65, allow_inf_nan=False)]


@router.post("")
def store(sample: MeterSample, x_api_key: str = Header(default="")):
    key = os.getenv("SELEC_TELEMETRY_KEY") or os.getenv("DC_TELEMETRY_KEY")
    if not key:
        raise HTTPException(503, "AC telemetry key is unavailable")
    if not compare_digest(key.encode(), x_api_key.encode()):
        raise HTTPException(401, "Invalid telemetry key")
    if sample.ts > time.time() + 60:
        raise HTTPException(422, "Meter timestamp is in the future")
    payload = sample.model_dump()
    with connect() as db:
        try:
            with db.transaction():
                stored = db.execute(INSERT, payload).rowcount == 1
        except UndefinedTable:
            try:
                # Serialize creation if the first authenticated posts overlap.
                db.execute("SELECT pg_advisory_xact_lock(729814)")
                db.execute(SCHEMA)
                stored = db.execute(INSERT, payload).rowcount == 1
            except InsufficientPrivilege as error:
                raise HTTPException(503, "AC telemetry table must be provisioned") from error
    return {"stored": stored}


@router.get("")
def summary(response: Response):
    response.headers["Cache-Control"] = "no-store"
    try:
        with connect() as db:
            row = db.execute(SUMMARY, ("selec_room",)).fetchone()
    except UndefinedTable:
        return None
    if row is None:
        return None
    row.pop("delta", None)
    return {
        **row,
        "stale": time.time() - row["ts"] > 30,
        "grid_factor": CEA_GRID_KG_CO2_PER_KWH,
        "grid_co2_kg": row["tracked_kwh"] * CEA_GRID_KG_CO2_PER_KWH,
    }
