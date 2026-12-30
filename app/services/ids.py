"""Публичные неповторяемые ID: AG/LC/US/PL/EQ/FD/RW."""
from __future__ import annotations

from sqlalchemy.orm import Session

from app.constants import ID_PREFIXES
from app.models import Sequence


class IdSequenceError(RuntimeError):
    pass


def next_public_id(db: Session, key: str, digits: int = 6) -> str:
    if key not in ID_PREFIXES:
        raise IdSequenceError(f"Неизвестный префикс ID: {key}")
    prefix = ID_PREFIXES[key]
    seq = db.get(Sequence, prefix, with_for_update=True)
    if seq is None:
        seq = Sequence(prefix=prefix, last_value=0)
        db.add(seq)
        db.flush()
    seq.last_value = int(seq.last_value) + 1
    db.flush()
    return f"{prefix}-{seq.last_value:0{digits}d}"
