"""Observability: one structured JSON log line per agent turn and per request.

PII is redacted before anything is written. Lines go to the `setuhaul`
logger (stdout under uvicorn), so any log shipper (CloudWatch, Datadog,
Loki) can index them. OpenTelemetry can replace this later with the same
field names as span attributes.
"""
from __future__ import annotations

import json
import logging
import sys

from app.pii import redact

logger = logging.getLogger("setuhaul")
if not logger.handlers:
    _h = logging.StreamHandler(sys.stdout)
    _h.setFormatter(logging.Formatter("%(message)s"))
    logger.addHandler(_h)
    logger.setLevel(logging.INFO)
    logger.propagate = False

_TEXT_FIELDS = ("message", "reply")
_MAX_TEXT = 300


def log_event(event: str, fields: dict) -> None:
    record = {"event": event}
    for k, v in fields.items():
        if k in _TEXT_FIELDS and isinstance(v, str):
            v = redact(v)[:_MAX_TEXT]
        record[k] = v
    logger.info(json.dumps(record, ensure_ascii=False, default=str))


def log_turn(fields: dict) -> None:
    log_event("agent_turn", fields)
