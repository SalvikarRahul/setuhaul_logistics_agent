"""PII redaction for logs and for driver text sent to the LLM.

Regex-based (Presidio-style recognisers, no extra dependency). Vehicle
registrations are kept in LLM input because the agent legitimately uses
them to confirm which truck the driver is in; they are still redacted from logs.
"""
from __future__ import annotations

import re

_EMAIL = re.compile(r"\b[\w.+-]+@[\w-]+\.[\w.-]+\b")
# +91 98765 43210, 098765-43210, 9876543210, +91-9000010001
_PHONE = re.compile(r"(?<!\w)(?:\+?91[\s-]?|0)?[6-9]\d{4}[\s-]?\d{5}(?!\w)")
# Indian driving licence: RJ14 20110012345 / RJ1420110012345 / RJ-14-2011-0012345
_LICENCE = re.compile(r"\b[A-Z]{2}[\s-]?\d{2}[\s-]?(?:19|20)\d{2}[\s-]?\d{7}\b", re.IGNORECASE)
# Vehicle registration: RJ14 GA 1234, RJ14DL1001, MH-12-AB-1234
_VEHICLE = re.compile(r"\b[A-Z]{2}[\s-]?\d{1,2}[\s-]?[A-Z]{1,3}[\s-]?\d{3,4}\b", re.IGNORECASE)
_AADHAAR = re.compile(r"(?<!\d)\d{4}[\s-]\d{4}[\s-]\d{4}(?!\d)")


def redact(text: str | None, keep_vehicle: bool = False) -> str | None:
    if not text:
        return text
    out = _EMAIL.sub("[EMAIL]", text)
    out = _LICENCE.sub("[LICENCE]", out)
    out = _AADHAAR.sub("[ID]", out)
    out = _PHONE.sub("[PHONE]", out)
    if not keep_vehicle:
        out = _VEHICLE.sub("[VEHICLE]", out)
    return out


def redact_for_llm(text: str) -> str:
    return redact(text, keep_vehicle=True)
