from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .models import FlightSnapshot

logger = logging.getLogger(__name__)


@dataclass
class FlightRecord:
    snapshot: FlightSnapshot
    last_checkin_at: int = 0
    approaching_sent: bool = False
    landed_at: int | None = None
    completed: bool = False
    last_country: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "snapshot": self.snapshot.to_dict(),
            "last_checkin_at": self.last_checkin_at,
            "approaching_sent": self.approaching_sent,
            "landed_at": self.landed_at,
            "completed": self.completed,
            "last_country": self.last_country,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> FlightRecord:
        return cls(
            snapshot=FlightSnapshot.from_dict(data["snapshot"]),
            last_checkin_at=int(data.get("last_checkin_at") or 0),
            approaching_sent=bool(data.get("approaching_sent", False)),
            landed_at=data.get("landed_at"),
            completed=bool(data.get("completed", False)),
            last_country=data.get("last_country"),
        )


class StateStore:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.records: dict[str, FlightRecord] = {}
        self.load()

    def load(self) -> None:
        if not self.path.exists():
            return
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            for key, val in (raw.get("flights") or {}).items():
                self.records[key] = FlightRecord.from_dict(val)
        except Exception as exc:
            logger.warning("Could not load state from %s (%s); starting fresh.", self.path, exc)
            self.records = {}

    def save(self) -> None:
        payload = {"flights": {k: v.to_dict() for k, v in self.records.items()}}
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        tmp.replace(self.path)

    def get(self, key: str) -> FlightRecord | None:
        return self.records.get(key)

    def set(self, key: str, record: FlightRecord) -> None:
        self.records[key] = record
