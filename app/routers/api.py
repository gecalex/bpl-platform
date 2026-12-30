"""JSON API: здоровье, уведомления (дополняется)."""
from __future__ import annotations

from fastapi import APIRouter

router = APIRouter()


@router.get("/api/health")
def api_health():
    return {"status": "ok"}
