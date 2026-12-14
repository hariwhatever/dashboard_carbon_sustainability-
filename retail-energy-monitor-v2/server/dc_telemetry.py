"""FastAPI routes for DC bench telemetry."""

import os
from datetime import datetime
from secrets import compare_digest
from typing import Annotated, Literal

import psycopg
from fastapi import APIRouter, Header, HTTPException, Query
from psycopg.errors import InsufficientPrivilege, UndefinedColumn
from psycopg.rows import dict_row
from pydantic import AwareDatetime, BaseModel, Field

CEA_GRID_KG_CO2_PER_KWH = 0.675
BASE_INSERT = """
    INSERT INTO dc_voltage (device_id, sample_id, sampled_at, voltage_v, source)
    VALUES (%(device_id)s, %(sample_id)s, %(sampled_at)s, %(voltage_v)s, %(source)s)
    ON CONFLICT (device_id, sample_id) DO NOTHING
"""
MOTOR_INSERT = """
    INSERT INTO dc_voltage (device_id, sample_id, sampled_at, voltage_v, current_a,
                            demo_energy_wh, demo_skipped_intervals, source)
    VALUES (%(device_id)s, %(sample_id)s, %(sampled_at)s, %(voltage_v)s, %(current_a)s,
            %(demo_energy_wh)s, %(demo_skipped_intervals)s, %(source)s)
    ON CONFLICT (device_id, sample_id) DO NOTHING
"""

# Reading optional fields via JSON also works before the additive migration.
OPTIONAL_FIELDS = """
    (to_jsonb(dc_voltage)->>'current_a')::double precision AS current_a,
    (to_jsonb(dc_voltage)->>'demo_energy_wh')::double precision AS demo_energy_wh,
    (to_jsonb(dc_voltage)->>'demo_skipped_intervals')::integer AS demo_skipped_intervals
"""


class VoltageReading(BaseModel):
    device_id: Annotated[str, Field(pattern=r"^[A-Za-z0-9_-]{1,64}$")]
    sample_id: Annotated[str, Field(pattern=r"^[A-Za-z0-9_-]{1,96}$")]
    sampled_at: AwareDatetime
    voltage_v: Annotated[float, Field(ge=0, le=36, allow_inf_nan=False)]
    current_a: Annotated[float, Field(ge=-30, le=30, allow_inf_nan=False)] | None = None
    demo_energy_wh: Annotated[float, Field(ge=0, allow_inf_nan=False)] | None = None
    demo_skipped_intervals: Annotated[int, Field(ge=0, le=2147483647)] | None = None
    source: Literal["bench_dc"]


class StoredVoltage(VoltageReading):
    received_at: datetime


class DashboardVoltage(BaseModel):
    voltage_v: float
    current_a: float | None = None
    power_w: float | None = None
    demo_energy_wh: float | None = None
    demo_grid_co2_g: float | None = None
    demo_skipped_intervals: int | None = None
    sampled_at: datetime


def connect():
    url = os.environ.get("DC_DATABASE_URL") or os.environ.get("DC_DATABASE_DATABASE_URL")
    if not url:
        raise HTTPException(503, "DC telemetry storage is unavailable")
    return psycopg.connect(url, connect_timeout=5, row_factory=dict_row)


def require_key(key: str):
    expected = os.environ.get("DC_TELEMETRY_KEY")
    if not expected:
        raise HTTPException(503, "DC telemetry authentication is unavailable")
    if not compare_digest(key.encode("utf-8"), expected.encode("utf-8")):
        raise HTTPException(401, "Invalid DC telemetry key")


def create_router():
    router = APIRouter(prefix="/api/dc", tags=["DC voltage"])

    @router.post("/voltage")
    def store(reading: VoltageReading, x_api_key: str = Header(default="")):
        require_key(x_api_key)
        payload = reading.model_dump()
        has_motor_fields = any(
            payload[field] is not None
            for field in ("current_a", "demo_energy_wh", "demo_skipped_intervals")
        )
        with connect() as db:
            if not has_motor_fields:
                return {"stored": db.execute(BASE_INSERT, payload).rowcount == 1}
            try:
                with db.transaction():
                    cursor = db.execute(MOTOR_INSERT, payload)
            except UndefinedColumn:
                # Only a keyed write with motor data can upgrade an older schema.
                try:
                    with db.transaction():
                        db.execute(
                            """
                            ALTER TABLE dc_voltage
                                ADD COLUMN IF NOT EXISTS current_a double precision CHECK (current_a BETWEEN -30 AND 30),
                                ADD COLUMN IF NOT EXISTS demo_energy_wh double precision CHECK (demo_energy_wh >= 0),
                                ADD COLUMN IF NOT EXISTS demo_skipped_intervals integer CHECK (demo_skipped_intervals >= 0)
                            """
                        )
                        cursor = db.execute(MOTOR_INSERT, payload)
                except InsufficientPrivilege as error:
                    raise HTTPException(503, "DC motor telemetry schema requires an update") from error
            return {"stored": cursor.rowcount == 1}

    @router.get("/voltage/latest", response_model=StoredVoltage | None)
    def latest(
        device_id: Annotated[str, Query(pattern=r"^[A-Za-z0-9_-]{1,64}$")],
        x_api_key: str = Header(default=""),
    ):
        require_key(x_api_key)
        with connect() as db:
            return db.execute(
                f"""
                SELECT device_id, sample_id, sampled_at, voltage_v, {OPTIONAL_FIELDS},
                       source, received_at
                FROM dc_voltage WHERE device_id = %s
                ORDER BY sampled_at DESC, received_at DESC, sample_id DESC LIMIT 1
                """,
                (device_id,),
            ).fetchone()

    @router.get("/voltage/dashboard", response_model=DashboardVoltage | None)
    def dashboard_voltage():
        device_id = os.environ.get("DC_PUBLIC_DEVICE_ID")
        if not device_id:
            return None
        with connect() as db:
            return db.execute(
                f"""
                SELECT voltage_v, current_a, voltage_v * current_a AS power_w,
                       demo_energy_wh, demo_energy_wh * %s AS demo_grid_co2_g,
                       demo_skipped_intervals, sampled_at
                FROM (
                    SELECT voltage_v, {OPTIONAL_FIELDS}, sampled_at
                    FROM dc_voltage WHERE device_id = %s
                    ORDER BY sampled_at DESC, received_at DESC, sample_id DESC LIMIT 1
                ) AS latest
                """,
                (CEA_GRID_KG_CO2_PER_KWH, device_id),
            ).fetchone()

    return router
