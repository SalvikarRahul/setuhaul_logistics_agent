"""Coordinator-side service functions (writes are transactional, like app.service).

* proactive "you'll miss your slot" messages to drivers
* priority-swap proposals: the agent or a coordinator proposes, only a
  coordinator approves, and approval moves both trucks in ONE transaction
* driver_exceptions bookkeeping so the console shows what drivers reported
"""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime

from app import scheduler as sched
from app.db import transaction
from app.errors import ServiceError, ShipmentNotFound
from app.ids import new_id
from app.service import book_in_transaction, now_iso


class ProposalError(ServiceError):
    pass


# ---------------------------------------------------------------------------
# Threads
# ---------------------------------------------------------------------------

OPEN_THREAD_STATUSES = ("OPEN", "WAITING_FOR_DRIVER", "WAITING_FOR_WAREHOUSE")


def get_or_create_thread(conn: sqlite3.Connection, driver_id: str, shipment_id: str | None = None) -> str:
    row = conn.execute(
        f"""
        SELECT thread_id FROM chat_threads
        WHERE driver_id = ? AND thread_status IN {OPEN_THREAD_STATUSES}
        ORDER BY opened_at DESC LIMIT 1
        """,
        (driver_id,),
    ).fetchone()
    if row:
        return row["thread_id"]
    thread_id = new_id("THR")
    conn.execute(
        """
        INSERT INTO chat_threads (thread_id, driver_id, shipment_id, opened_at, thread_status, thread_intent)
        VALUES (?, ?, ?, ?, 'OPEN', 'UNKNOWN')
        """,
        (thread_id, driver_id, shipment_id, now_iso()),
    )
    return thread_id


def thread_language(conn: sqlite3.Connection, thread_id: str) -> str | None:
    row = conn.execute("SELECT preferred_language FROM chat_threads WHERE thread_id = ?", (thread_id,)).fetchone()
    return row["preferred_language"] if row else None


def set_thread_language_and_intent(conn: sqlite3.Connection, thread_id: str, language: str, intent: str) -> None:
    conn.execute(
        """
        UPDATE chat_threads
        SET preferred_language = ?,
            thread_intent = CASE WHEN thread_intent = 'UNKNOWN' AND ? != 'UNKNOWN' THEN ? ELSE thread_intent END
        WHERE thread_id = ?
        """,
        (language, intent, intent, thread_id),
    )


def _post_agent_message(conn: sqlite3.Connection, thread_id: str, text: str) -> None:
    conn.execute(
        """
        INSERT INTO chat_messages (chat_message_id, thread_id, sender_type, message_text, message_ts)
        VALUES (?, ?, 'AGENT', ?, ?)
        """,
        (new_id("MSG"), thread_id, text, now_iso()),
    )


# ---------------------------------------------------------------------------
# Proactive at-risk notifications
# ---------------------------------------------------------------------------

def _fmt_time(ts: str) -> str:
    return datetime.fromisoformat(ts).strftime("%H:%M")


def _at_risk_text(lang: str, risk: dict, options: list[dict]) -> str:
    slot, eta, dock = _fmt_time(risk["slot_start_ts"]), _fmt_time(risk["effective_eta_ts"]), risk["planned_dock_code"]
    opts = ", ".join(f"{_fmt_time(o['slot_start_ts'])} on {o['dock_code']}" for o in options[:3])
    dock_down = "DOCK_DOWN" in risk["risk_codes"]
    if lang == "hi":
        why = f"डॉक {dock} अभी उपलब्ध नहीं है" if dock_down else f"आपका ETA {eta} है"
        tail = f" नए विकल्प: {opts}। कौन सा चाहिए, या क्या हुआ है बताइए?" if opts else " अभी कोई और स्लॉट खाली नहीं है, कोऑर्डिनेटर मदद करेंगे।"
        return f"नमस्ते! {risk['shipment_id']} का {slot} स्लॉट ({dock}) छूट सकता है, क्योंकि {why}।{tail}"
    if lang == "hi-Latn":
        why = f"dock {dock} abhi available nahi hai" if dock_down else f"aapka ETA {eta} hai"
        tail = f" Naye options: {opts}. Kaunsa chahiye, ya batayein kya hua?" if opts else " Abhi koi aur slot khali nahi hai, coordinator madad karenge."
        return f"Namaste! {risk['shipment_id']} ka {slot} slot ({dock}) miss ho sakta hai, kyunki {why}.{tail}"
    why = f"dock {dock} is unavailable" if dock_down else f"your ETA is {eta}"
    tail = f" Open options: {opts}. Which one works, or tell me what's happening?" if opts else " No other slot is free right now; a coordinator will help."
    return f"Heads up: your {slot} slot on {dock} for {risk['shipment_id']} is at risk because {why}.{tail}"


def notify_at_risk(conn: sqlite3.Connection, shipment_id: str, created_by: str) -> dict:
    """Message the driver about an at-risk slot, once per appointment."""
    risk = sched.is_at_risk(conn, shipment_id)
    if risk is None:
        return {"notified": False, "reason": "shipment is not at risk"}
    options = [o.as_dict() for o in sched.rank_slots(conn, shipment_id, limit=3)]
    with transaction(conn) as c:
        if c.execute(
            "SELECT 1 FROM proactive_notifications WHERE appointment_id = ?", (risk["appointment_id"],)
        ).fetchone():
            return {"notified": False, "reason": "driver already notified for this appointment"}
        thread_id = get_or_create_thread(c, risk["driver_id"], shipment_id)
        text = _at_risk_text(thread_language(c, thread_id) or "en", risk, options)
        _post_agent_message(c, thread_id, text)
        c.execute(
            """
            INSERT INTO proactive_notifications
                (notification_id, appointment_id, shipment_id, thread_id, risk_reason, created_at, created_by)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (new_id("NTF"), risk["appointment_id"], shipment_id, thread_id,
             "; ".join(risk["risk_reasons"]), now_iso(), created_by),
        )
        c.execute(
            "UPDATE chat_threads SET thread_status = 'WAITING_FOR_DRIVER' WHERE thread_id = ? AND thread_status = 'OPEN'",
            (thread_id,),
        )
    return {"notified": True, "thread_id": thread_id, "message": text, "options": options}


# ---------------------------------------------------------------------------
# Priority swaps
# ---------------------------------------------------------------------------

def create_swap_proposal(conn: sqlite3.Connection, shipment_id: str, source_thread_id: str | None = None) -> dict:
    swap = sched.find_swap(conn, shipment_id)
    if swap is None:
        return {"proposed": False, "reason": "no swap would help: no lower-priority truck holds a meaningfully earlier slot"}
    with transaction(conn) as c:
        existing = c.execute(
            "SELECT proposal_id FROM reschedule_proposals WHERE requesting_shipment_id = ? AND proposal_status = 'PENDING'",
            (shipment_id,),
        ).fetchone()
        if existing:
            return {"proposed": False, "reason": "a swap is already waiting for coordinator approval",
                    "proposal_id": existing["proposal_id"]}
        proposal_id = new_id("PRP")
        rs, alt = swap["requested_slot"], swap["alternative_slot"]
        reason = (
            f"{swap['requesting_priority']} {shipment_id} takes {rs['dock_code']} {_fmt_time(rs['slot_start_ts'])} "
            f"(saves {swap['wait_saved_min']} min); {swap['displaced_priority']} {swap['displaced_shipment_id']} "
            f"moves to {alt['dock_code']} {_fmt_time(alt['slot_start_ts'])} (+{swap['displaced_extra_wait_min']} min)"
        )
        c.execute(
            """
            INSERT INTO reschedule_proposals
                (proposal_id, proposal_type, requesting_shipment_id, requested_slot_id, displaced_shipment_id,
                 displaced_appointment_id, alternative_slot_id, wait_saved_min, displaced_extra_wait_min,
                 reason, source_thread_id, proposal_status, created_at)
            VALUES (?, 'SWAP', ?, ?, ?, ?, ?, ?, ?, ?, ?, 'PENDING', ?)
            """,
            (proposal_id, shipment_id, rs["slot_id"], swap["displaced_shipment_id"],
             swap["displaced_appointment_id"], alt["slot_id"], swap["wait_saved_min"] or 0,
             swap["displaced_extra_wait_min"], reason, source_thread_id, now_iso()),
        )
    return {"proposed": True, "proposal_id": proposal_id, "reason": reason, "swap": swap}


def list_proposals(conn: sqlite3.Connection, status: str | None = "PENDING") -> list[dict]:
    rows = conn.execute(
        """
        SELECT p.*, rs.slot_start_ts AS requested_slot_start_ts, rd.dock_code AS requested_dock_code,
               al.slot_start_ts AS alternative_slot_start_ts, ad.dock_code AS alternative_dock_code
        FROM reschedule_proposals p
        JOIN appointment_slots rs ON rs.slot_id = p.requested_slot_id JOIN docks rd ON rd.dock_id = rs.dock_id
        JOIN appointment_slots al ON al.slot_id = p.alternative_slot_id JOIN docks ad ON ad.dock_id = al.dock_id
        WHERE (:status IS NULL OR p.proposal_status = :status)
        ORDER BY p.created_at DESC
        """,
        {"status": status},
    ).fetchall()
    return [dict(r) for r in rows]


def decide_proposal(conn: sqlite3.Connection, proposal_id: str, approve: bool, decided_by: str, note: str | None = None) -> dict:
    """Approve: move the displaced truck first, then give the urgent truck the
    freed slot, all in one transaction (either both move or neither does).
    Both drivers get a message in their chat."""
    with transaction(conn) as c:
        p = c.execute("SELECT * FROM reschedule_proposals WHERE proposal_id = ?", (proposal_id,)).fetchone()
        if p is None:
            raise ProposalError(f"proposal {proposal_id} not found")
        if p["proposal_status"] != "PENDING":
            raise ProposalError(f"proposal {proposal_id} is already {p['proposal_status']}")
        now = now_iso()
        if not approve:
            c.execute(
                "UPDATE reschedule_proposals SET proposal_status='REJECTED', decided_at=?, decided_by=?, decision_note=? WHERE proposal_id=?",
                (now, decided_by, note, proposal_id),
            )
            return {"proposal_id": proposal_id, "proposal_status": "REJECTED"}

        still_there = c.execute(
            "SELECT 1 FROM appointments WHERE appointment_id = ? AND is_current = 1 AND appointment_status IN ('PENDING_CONFIRMATION','CONFIRMED')",
            (p["displaced_appointment_id"],),
        ).fetchone()
        if not still_there:
            c.execute(
                "UPDATE reschedule_proposals SET proposal_status='EXPIRED', decided_at=?, decided_by=?, decision_note=? WHERE proposal_id=?",
                (now, decided_by, "displaced appointment changed since the proposal was made", proposal_id),
            )
            return {"proposal_id": proposal_id, "proposal_status": "EXPIRED"}

        moved = book_in_transaction(c, p["displaced_shipment_id"], p["alternative_slot_id"], "MANUAL_OVERRIDE", now)
        took = book_in_transaction(c, p["requesting_shipment_id"], p["requested_slot_id"], "MANUAL_OVERRIDE", now)
        c.execute(
            "UPDATE reschedule_proposals SET proposal_status='APPROVED', decided_at=?, decided_by=?, decision_note=? WHERE proposal_id=?",
            (now, decided_by, note, proposal_id),
        )
        for shipment_id, appt, msg in (
            (p["displaced_shipment_id"], moved,
             "Operations moved your {sid} appointment to {t} on {d} to make room for an urgent load. Sorry for the change."),
            (p["requesting_shipment_id"], took,
             "Good news: operations approved an earlier slot for {sid}: {t} on {d}."),
        ):
            slot = c.execute(
                "SELECT sl.slot_start_ts, d.dock_code FROM appointment_slots sl JOIN docks d ON d.dock_id = sl.dock_id WHERE sl.slot_id = ?",
                (appt["slot_id"],),
            ).fetchone()
            driver = c.execute("SELECT driver_id FROM shipments WHERE shipment_id = ?", (shipment_id,)).fetchone()
            thread_id = get_or_create_thread(c, driver["driver_id"], shipment_id)
            _post_agent_message(c, thread_id, msg.format(sid=shipment_id, t=_fmt_time(slot["slot_start_ts"]), d=slot["dock_code"]))
    return {"proposal_id": proposal_id, "proposal_status": "APPROVED", "displaced": moved, "requesting": took}


# ---------------------------------------------------------------------------
# Driver exceptions (what drivers reported, for the console)
# ---------------------------------------------------------------------------

_REASON_TO_TYPE = {"TRAFFIC": "TRAFFIC", "BREAKDOWN": "BREAKDOWN", "WEATHER": "WEATHER"}


def record_exception_from_eta(conn: sqlite3.Connection, driver_id: str, thread_id: str, shipment_id: str,
                              declared_eta_ts: str, delay_reason_code: str | None, note: str | None) -> None:
    """Upsert one exception row per (thread, shipment) when a driver reports a new ETA."""
    s = conn.execute(
        "SELECT original_eta_ts, priority_code FROM shipments WHERE shipment_id = ?", (shipment_id,)
    ).fetchone()
    if s is None:
        raise ShipmentNotFound(shipment_id)
    delay = int((datetime.fromisoformat(declared_eta_ts) - datetime.fromisoformat(s["original_eta_ts"])).total_seconds() // 60)
    etype = "EARLY_ARRIVAL" if delay < 0 else _REASON_TO_TYPE.get(delay_reason_code or "", "DELAY")
    severity = "CRITICAL" if s["priority_code"] == "CRITICAL" and delay > 30 else (
        "HIGH" if delay > 90 or s["priority_code"] in ("CRITICAL", "HIGH") else ("MEDIUM" if delay > 30 else "LOW"))
    dedupe = f"{thread_id}:{shipment_id}"
    with transaction(conn) as c:
        existing = c.execute("SELECT exception_id FROM driver_exceptions WHERE dedupe_key = ?", (dedupe,)).fetchone()
        if existing:
            c.execute(
                """
                UPDATE driver_exceptions SET exception_type=?, reported_delay_min=?, declared_eta_ts=?,
                       severity_code=?, description=?, reported_at=?
                WHERE exception_id=?
                """,
                (etype, max(delay, 0), declared_eta_ts, severity, note or etype, now_iso(), existing["exception_id"]),
            )
        else:
            c.execute(
                """
                INSERT INTO driver_exceptions
                    (exception_id, shipment_id, driver_id, thread_id, exception_type, reported_at,
                     reported_delay_min, declared_eta_ts, severity_code, exception_status, description, dedupe_key)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'OPEN', ?, ?)
                """,
                (new_id("EXC"), shipment_id, driver_id, thread_id, etype, now_iso(), max(delay, 0),
                 declared_eta_ts, severity, note or etype, dedupe),
            )


def set_exception_status(conn: sqlite3.Connection, thread_id: str, shipment_id: str | None, status: str) -> None:
    conn.execute(
        """
        UPDATE driver_exceptions SET exception_status = ?
        WHERE thread_id = ? AND (? IS NULL OR shipment_id = ?)
          AND exception_status NOT IN ('RESOLVED','DUPLICATE','CANCELLED')
        """,
        (status, thread_id, shipment_id, shipment_id),
    )


# ---------------------------------------------------------------------------
# Console read models
# ---------------------------------------------------------------------------

def list_escalations(conn: sqlite3.Connection) -> list[dict]:
    rows = conn.execute(
        """
        SELECT t.thread_id, t.driver_id, d.driver_name, t.shipment_id, t.thread_intent, t.opened_at,
               t.preferred_language,
               (SELECT m.message_text FROM chat_messages m WHERE m.thread_id = t.thread_id AND m.sender_type = 'SYSTEM'
                 ORDER BY m.message_ts DESC LIMIT 1) AS reason,
               (SELECT m.message_text FROM chat_messages m WHERE m.thread_id = t.thread_id AND m.sender_type = 'DRIVER'
                 ORDER BY m.message_ts DESC LIMIT 1) AS last_driver_message,
               (SELECT MAX(m.message_ts) FROM chat_messages m WHERE m.thread_id = t.thread_id) AS last_activity
        FROM chat_threads t JOIN drivers d ON d.driver_id = t.driver_id
        WHERE t.thread_status = 'ESCALATED'
        ORDER BY last_activity DESC
        """
    ).fetchall()
    return [dict(r) for r in rows]


def list_exceptions(conn: sqlite3.Connection, open_only: bool = True) -> list[dict]:
    rows = conn.execute(
        """
        SELECT e.*, s.priority_code FROM driver_exceptions e LEFT JOIN shipments s ON s.shipment_id = e.shipment_id
        WHERE (? = 0 OR e.exception_status NOT IN ('RESOLVED','DUPLICATE','CANCELLED'))
        ORDER BY CASE e.severity_code WHEN 'CRITICAL' THEN 0 WHEN 'HIGH' THEN 1 WHEN 'MEDIUM' THEN 2 ELSE 3 END,
                 e.reported_at DESC
        """,
        (1 if open_only else 0,),
    ).fetchall()
    return [dict(r) for r in rows]


def facilities(conn: sqlite3.Connection) -> list[dict]:
    return [dict(r) for r in conn.execute(
        "SELECT facility_id, facility_name, city, open_time, close_time FROM facilities WHERE active_flag = 1 ORDER BY facility_id"
    )]


def dumps(obj) -> str:
    return json.dumps(obj, default=str)
