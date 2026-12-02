"""FastAPI routes for voltage-only bench telemetry."""

import os
from datetime import datetime
from secrets import compare_digest
from typing import Annotated, Literal

import psycopg
from fastapi import APIRouter, Header, HTTPException, Query
from psycopg.rows import dict_row
from pydantic import AwareDatetime, BaseModel, Field


class VoltageReading(BaseModel):
    device_id: Annotated[str, Field(pattern=r"^[A-Za-z0-9_-]{1,64}$")]
    sample_id: Annotated[str, Field(pattern=r"^[A-Za-z0-9_-]{1,96}$")]
    sampled_at: AwareDatetime
    voltage_v: Annotated[float, Field(ge=0, le=36, allow_inf_nan=False)]
    source: Literal["bench_dc"]


class StoredVoltage(VoltageReading):
    received_at: datetime


class DashboardVoltage(BaseModel):
    voltage_v: float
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
        with connect() as db:
            cursor = db.execute(
                """
                INSERT INTO dc_voltage
                    (device_id, sample_id, sampled_at, voltage_v, source)
                VALUES (%(device_id)s, %(sample_id)s, %(sampled_at)s,
                        %(voltage_v)s, %(source)s)
                ON CONFLICT (device_id, sample_id) DO NOTHING
                """,
                reading.model_dump(),
            )
            return {"stored": cursor.rowcount == 1}

    @router.get("/voltage/latest", response_model=StoredVoltage | None)
    def latest(
        device_id: Annotated[str, Query(pattern=r"^[A-Za-z0-9_-]{1,64}$")],
        x_api_key: str = Header(default=""),
    ):
        require_key(x_api_key)
        with connect() as db:
            return db.execute(
                """
                SELECT device_id, sample_id, sampled_at, voltage_v, source, received_at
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
                """
                SELECT voltage_v, sampled_at
                FROM dc_voltage WHERE device_id = %s
                ORDER BY sampled_at DESC, received_at DESC, sample_id DESC LIMIT 1
                """,
                (device_id,),
            ).fetchone()

    return router
