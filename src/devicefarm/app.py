"""FastAPI application factory. Routers from later WPs are mounted here."""

from __future__ import annotations

from typing import Literal

from fastapi import FastAPI
from pydantic import BaseModel, ConfigDict


class HealthResponse(BaseModel):
    """Liveness only; readiness (ADB, DB) is `/ready`, a later WP."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    status: Literal["ok"]


def create_app() -> FastAPI:
    """Build the app; no I/O happens until a request arrives."""
    app = FastAPI(title="devicefarm")

    @app.get("/health")
    async def health() -> HealthResponse:
        return HealthResponse(status="ok")

    return app
