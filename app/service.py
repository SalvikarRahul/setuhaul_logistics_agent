"""Plain, typed service-layer functions ("tools") for the SetuHaul agent.

These are the only functions allowed to write to the operational tables.
Every write happens inside a single DB transaction (see app.db.transaction)
so the LLM layer never has to reason about partial state or locking -- it
just calls a function and gets back a result or a typed error.
"""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta, timezone

from app.db import transaction
from app.errors import (
    AppointmentConflict,
    HoldMismatch,
    HoldNotActive,
    HoldNotFound,
    ImplausibleEta,
    ShipmentAmbiguous,
    ShipmentNotFound,
    SlotNotFound,
    SlotUnavailable,
    ThreadNotFound,
)
from app.ids import new_id

IST = timezone(timedelta(hours=5, minutes=30))

ACTIVE_APPOINTMENT_STATUSES = ("PENDING_CONFIRMATION", "CONFIRMED", "IN_PROGRESS")


def now_iso() -> str:
    return datetime.now(IST).strftime("%Y-%m-%dT%H:%M:%S+05:30")


def _validate_eta_plausibility(original_eta_ts: str, declared_eta_ts: str, shipment_id: str) -> None:
    """Catch LLM date-arithmetic slips (wrong month/day/year) before they
    corrupt the shipment record. A real delay is hours, occasionally a day or
    two -- never months. Everything in this dataset is single-day trucking
    operations, so a declared ETA more than a few days from the shipment's
    original ETA is essentially always a bad date, not a real delay.
    """
    try:
        original = datetime.fromisoformat(original_eta_ts)
        declared = datetime.fromisoformat(declared_eta_ts)
    except ValueError as exc:
        raise ImplausibleEta(
            f"declared_eta_ts '{declared_eta_ts}' is not a valid ISO-8601 timestamp"
        ) from exc
    delta = declared - original
    if abs(delta) > timedelta(days=3):
        raise ImplausibleEta(
            f"declared_eta_ts {declared_eta_ts} is {delta} away from {shipment_id}'s original ETA "
            f"{original_eta_ts} -- that's not a plausible delay. Re-check the DATE (not just the "
            f"time-of-day): reuse the year/month/day from the shipment's own timestamps, don't "
            f"substitute today's real-world calendar date."
        )


def _expire_stale_holds(conn: sqlite3.Connection, now: str) -> None:
    conn.execute(
        """
        UPDATE slot_holds
        SET hold_status = 'EXPIRED'
        WHERE hold_status = 'ACTIVE' AND expires_at < ?
        """,
        (now,),
    )


# ---------------------------------------------------------------------------
# Identity / context
# ---------------------------------------------------------------------------

def get_driver_profile(conn: sqlite3.Connection, driver_id: str) -> dict | None:
    row = conn.execute(
        "SELECT driver_id, driver_name, driver_status, home_base_city FROM drivers WHERE driver_id = ?",
        (driver_id,),
    ).fetchone()
    return dict(row) if row else None


def get_driver_active_shipments(conn: sqlite3.Connection, driver_id: str) -> list[dict]:
    rows = conn.execute(
        """
        SELECT s.shipment_id, s.order_reference, s.destination_facility_id,
               f.facility_name AS destination_facility_name, f.city AS destination_city,
               s.current_status, s.priority_code, s.original_eta_ts, s.latest_eta_ts,
               veh.registration_number AS vehicle_registration_number
        FROM shipments s
        LEFT JOIN facilities f ON f.facility_id = s.destination_facility_id
        LEFT JOIN vehicles veh ON veh.vehicle_id = s.vehicle_id
        WHERE s.driver_id = ?
          AND s.current_status NOT IN ('COMPLETED', 'CANCELLED')
        ORDER BY s.original_eta_ts
        """,
        (driver_id,),
    ).fetchall()
    return [dict(r) for r in rows]


def get_driver_thread_history(conn: sqlite3.Connection, driver_id: str) -> dict:
    """Read-only lookup for the UI: the driver's most recent thread (any
    status) plus its full message log, newest thread first. Does not create
    a thread -- that only happens on an inbound chat message.
    """
    thread = conn.execute(
        """
        SELECT thread_id, thread_status, shipment_id, opened_at
        FROM chat_threads
        WHERE driver_id = ?
        ORDER BY opened_at DESC LIMIT 1
        """,
        (driver_id,),
    ).fetchone()
    if thread is None:
        return {"thread_id": None, "thread_status": None, "shipment_id": None, "messages": []}

    rows = conn.execute(
        """
        SELECT sender_type, message_text, message_ts
        FROM chat_messages
        WHERE thread_id = ?
        ORDER BY message_ts ASC
        """,
        (thread["thread_id"],),
    ).fetchall()
    return {
        "thread_id": thread["thread_id"],
        "thread_status": thread["thread_status"],
        "shipment_id": thread["shipment_id"],
        "messages": [dict(r) for r in rows],
    }


def resolve_shipment_for_driver(conn: sqlite3.Connection, driver_id: str, shipment_id: str | None) -> str:
    """Disambiguation gate described in the implementation guide section 5.1.

    Never guess: if the caller didn't already know the shipment_id and the
    driver has more than one active shipment, force a clarifying question
    instead of picking one.
    """
    active = get_driver_active_shipments(conn, driver_id)
    if shipment_id:
        if any(s["shipment_id"] == shipment_id for s in active):
            return shipment_id
        raise ShipmentNotFound(f"{shipment_id} is not an active shipment for driver {driver_id}")
    if len(active) == 1:
        return active[0]["shipment_id"]
    if len(active) == 0:
        raise ShipmentNotFound(f"driver {driver_id} has no active shipments")
    raise ShipmentAmbiguous(driver_id, [s["shipment_id"] for s in active])


def get_shipment_context(conn: sqlite3.Connection, shipment_id: str) -> dict:
    row = conn.execute(
        """
        SELECT s.shipment_id, s.driver_id, s.vehicle_id, s.destination_facility_id,
               s.priority_code, s.required_dock_type, s.temperature_control_required,
               s.load_weight_kg, s.expected_unload_min, s.current_status,
               v.effective_eta_ts, v.eta_source, v.eta_confidence,
               v.appointment_id, v.slot_id, v.slot_start_ts, v.slot_end_ts,
               v.planned_dock_code, v.gate_in_ts, v.queue_state, v.queue_position,
               v.actual_dock_code
        FROM shipments s
        JOIN v_inbound_operational_state v ON v.shipment_id = s.shipment_id
        WHERE s.shipment_id = ?
        """,
        (shipment_id,),
    ).fetchone()
    if row is None:
        raise ShipmentNotFound(shipment_id)
    return dict(row)


# ---------------------------------------------------------------------------
# ETA
# ---------------------------------------------------------------------------

def record_eta_update(
    conn: sqlite3.Connection,
    shipment_id: str,
    declared_eta_ts: str,
    confidence_code: str = "MEDIUM",
    delay_reason_code: str | None = None,
    note: str | None = None,
    source_type: str = "DRIVER_DECLARED",
    reported_by_driver_id: str | None = None,
) -> dict:
    with transaction(conn) as c:
        shipment = c.execute(
            "SELECT original_eta_ts FROM shipments WHERE shipment_id = ?", (shipment_id,)
        ).fetchone()
        if shipment is None:
            raise ShipmentNotFound(shipment_id)
        _validate_eta_plausibility(shipment["original_eta_ts"], declared_eta_ts, shipment_id)

        eta_update_id = new_id("ETA")
        created_at = now_iso()
        c.execute(
            """
            INSERT INTO eta_updates
                (eta_update_id, shipment_id, source_type, reported_by_driver_id,
                 declared_eta_ts, confidence_code, delay_reason_code, note, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                eta_update_id, shipment_id, source_type, reported_by_driver_id,
                declared_eta_ts, confidence_code, delay_reason_code, note, created_at,
            ),
        )
        c.execute(
            "UPDATE shipments SET latest_eta_ts = ?, updated_at = ? WHERE shipment_id = ?",
            (declared_eta_ts, created_at, shipment_id),
        )
        return {
            "eta_update_id": eta_update_id,
            "shipment_id": shipment_id,
            "declared_eta_ts": declared_eta_ts,
            "confidence_code": confidence_code,
        }


# ---------------------------------------------------------------------------
# Slot search
# ---------------------------------------------------------------------------

def list_feasible_slots(
    conn: sqlite3.Connection,
    shipment_id: str,
    after_ts: str | None = None,
    limit: int = 5,
) -> list[dict]:
    shipment = conn.execute(
        """
        SELECT destination_facility_id, required_dock_type, temperature_control_required,
               load_weight_kg, expected_unload_min
        FROM shipments WHERE shipment_id = ?
        """,
        (shipment_id,),
    ).fetchone()
    if shipment is None:
        raise ShipmentNotFound(shipment_id)

    if after_ts is None:
        eta_row = conn.execute(
            "SELECT effective_eta_ts FROM v_latest_eta WHERE shipment_id = ?", (shipment_id,)
        ).fetchone()
        after_ts = eta_row["effective_eta_ts"] if eta_row else now_iso()

    facility = conn.execute(
        "SELECT open_time, close_time FROM facilities WHERE facility_id = ?",
        (shipment["destination_facility_id"],),
    ).fetchone()

    last_start_row = conn.execute(
        """
        SELECT rule_value FROM facility_rules
        WHERE facility_id = ? AND rule_type = 'LAST_NEW_START_TIME' AND active_flag = 1
        """,
        (shipment["destination_facility_id"],),
    ).fetchone()
    last_start = last_start_row["rule_value"] if last_start_row else None

    now = now_iso()
    _expire_stale_holds(conn, now)

    rows = conn.execute(
        f"""
        SELECT sa.slot_id, sa.facility_id, sa.dock_code, sa.dock_type,
               sa.slot_start_ts, sa.slot_end_ts
        FROM v_slot_availability sa
        WHERE sa.facility_id = :facility_id
          AND sa.availability_status = 'AVAILABLE'
          AND sa.slot_start_ts >= :after_ts
          AND (:required_dock_type = 'ANY' OR sa.dock_type = :required_dock_type)
          AND (:temp_required = 0 OR sa.supports_refrigerated = 1)
          AND sa.max_vehicle_weight_kg >= :load_weight_kg
          AND (julianday(sa.slot_end_ts) - julianday(sa.slot_start_ts)) * 24 * 60 >= :unload_min
          AND substr(sa.slot_start_ts, 12, 5) >= :open_time
          AND substr(sa.slot_start_ts, 12, 5) < :close_time
          AND (:last_start IS NULL OR substr(sa.slot_start_ts, 12, 5) <= :last_start)
          AND NOT EXISTS (
              SELECT 1 FROM slot_holds h
              WHERE h.slot_id = sa.slot_id AND h.hold_status = 'ACTIVE' AND h.expires_at > :now
                AND h.shipment_id != :shipment_id
          )
        ORDER BY sa.slot_start_ts, sa.dock_code
        LIMIT :limit
        """,
        {
            "facility_id": shipment["destination_facility_id"],
            "after_ts": after_ts,
            "required_dock_type": shipment["required_dock_type"],
            "temp_required": shipment["temperature_control_required"],
            "load_weight_kg": shipment["load_weight_kg"],
            "unload_min": shipment["expected_unload_min"],
            "open_time": facility["open_time"],
            "close_time": facility["close_time"],
            "shipment_id": shipment_id,
            "last_start": last_start,
            "now": now,
            "limit": limit,
        },
    ).fetchall()
    return [dict(r) for r in rows]


# ---------------------------------------------------------------------------
# Holds (SHOWN -> HELD)
# ---------------------------------------------------------------------------

def hold_slot(
    conn: sqlite3.Connection,
    shipment_id: str,
    slot_id: str,
    thread_id: str,
    ttl_seconds: int = 120,
) -> dict:
    with transaction(conn) as c:
        now = now_iso()
        _expire_stale_holds(c, now)

        slot = c.execute(
            "SELECT slot_status FROM appointment_slots WHERE slot_id = ?", (slot_id,)
        ).fetchone()
        if slot is None:
            raise SlotNotFound(slot_id)
        if slot["slot_status"] != "OPEN":
            raise SlotUnavailable(f"{slot_id} is {slot['slot_status']}")

        active_appt = c.execute(
            f"""
            SELECT 1 FROM appointments
            WHERE slot_id = ? AND appointment_status IN {ACTIVE_APPOINTMENT_STATUSES}
            """,
            (slot_id,),
        ).fetchone()
        if active_appt is not None:
            raise SlotUnavailable(f"{slot_id} already has an active appointment")

        active_hold = c.execute(
            "SELECT 1 FROM slot_holds WHERE slot_id = ? AND hold_status = 'ACTIVE'", (slot_id,)
        ).fetchone()
        if active_hold is not None:
            raise SlotUnavailable(f"{slot_id} is currently held by another thread")

        hold_id = new_id("HOLD")
        expires_at = (datetime.now(IST) + timedelta(seconds=ttl_seconds)).strftime(
            "%Y-%m-%dT%H:%M:%S+05:30"
        )
        try:
            c.execute(
                """
                INSERT INTO slot_holds
                    (hold_id, slot_id, thread_id, shipment_id, held_at, expires_at, hold_status)
                VALUES (?, ?, ?, ?, ?, ?, 'ACTIVE')
                """,
                (hold_id, slot_id, thread_id, shipment_id, now, expires_at),
            )
        except sqlite3.IntegrityError as exc:
            raise SlotUnavailable(f"{slot_id} was just held by another thread") from exc

        return {"hold_id": hold_id, "slot_id": slot_id, "expires_at": expires_at}


def cancel_hold(conn: sqlite3.Connection, hold_id: str) -> None:
    with transaction(conn) as c:
        row = c.execute(
            "SELECT hold_status FROM slot_holds WHERE hold_id = ?", (hold_id,)
        ).fetchone()
        if row is None:
            raise HoldNotFound(hold_id)
        if row["hold_status"] == "ACTIVE":
            c.execute(
                "UPDATE slot_holds SET hold_status = 'RELEASED' WHERE hold_id = ?", (hold_id,)
            )


# ---------------------------------------------------------------------------
# Appointment (REQUESTED -> CONFIRMED). The only writer of `appointments`.
# ---------------------------------------------------------------------------

EXTENSION_BLOCK_PREFIX = "Extended unload for "


def _slot_incompatibility(c: sqlite3.Connection, shipment_id: str, slot_id: str) -> str | None:
    """Hard compatibility check at booking time (defence in depth: the LLM only
    ever sees slots from the scheduler, but a booking must never depend on that)."""
    row = c.execute(
        """
        SELECT s.destination_facility_id, s.required_dock_type, s.temperature_control_required,
               s.load_weight_kg, sl.facility_id, sl.slot_status, d.dock_type, d.supports_refrigerated,
               d.max_vehicle_weight_kg, d.dock_status,
               (SELECT rule_value FROM facility_rules r WHERE r.facility_id = sl.facility_id
                  AND r.rule_type = 'HEAVY_DOCK_REQUIRED_KG' AND r.active_flag = 1) AS heavy_kg
        FROM shipments s, appointment_slots sl JOIN docks d ON d.dock_id = sl.dock_id
        WHERE s.shipment_id = ? AND sl.slot_id = ?
        """,
        (shipment_id, slot_id),
    ).fetchone()
    if row is None:
        return None  # unknown ids are reported by the callers' own lookups
    if row["slot_status"] != "OPEN":
        return f"slot is {row['slot_status']}"
    if row["facility_id"] != row["destination_facility_id"]:
        return "slot is at a different facility than the shipment's destination"
    if row["dock_status"] != "ACTIVE":
        return f"dock is {row['dock_status']}"
    need = row["required_dock_type"]
    if row["heavy_kg"] and row["load_weight_kg"] > int(row["heavy_kg"]):
        need = "HEAVY"
    if need != "ANY" and row["dock_type"] != need:
        return f"shipment needs a {need} dock, slot is on a {row['dock_type']} dock"
    if row["temperature_control_required"] and not row["supports_refrigerated"]:
        return "temperature-controlled load needs a refrigerated dock"
    if row["max_vehicle_weight_kg"] < row["load_weight_kg"]:
        return "load is heavier than the dock's limit"
    return None


def _continuation_needed(c: sqlite3.Connection, shipment_id: str, slot_id: str) -> str | None:
    """If the unload doesn't fit in this slot, return the back-to-back slot on
    the same dock that must also be taken; raise if that slot isn't free."""
    row = c.execute(
        """
        SELECT s.expected_unload_min, sl.dock_id, sl.slot_start_ts, sl.slot_end_ts,
               (julianday(sl.slot_end_ts) - julianday(sl.slot_start_ts)) * 1440 AS len_min
        FROM shipments s, appointment_slots sl WHERE s.shipment_id = ? AND sl.slot_id = ?
        """,
        (shipment_id, slot_id),
    ).fetchone()
    if row is None or row["len_min"] + 0.5 >= row["expected_unload_min"]:
        return None
    nxt = c.execute(
        f"""
        SELECT sl.slot_id, sl.slot_status, sl.slot_end_ts,
               (SELECT 1 FROM appointments a WHERE a.slot_id = sl.slot_id
                  AND a.appointment_status IN {ACTIVE_APPOINTMENT_STATUSES}) AS occupied,
               (SELECT 1 FROM slot_holds h WHERE h.slot_id = sl.slot_id AND h.hold_status = 'ACTIVE'
                  AND h.shipment_id != ?) AS held
        FROM appointment_slots sl WHERE sl.dock_id = ? AND sl.slot_start_ts = ?
        """,
        (shipment_id, row["dock_id"], row["slot_end_ts"]),
    ).fetchone()
    total = row["len_min"] + (
        (datetime.fromisoformat(nxt["slot_end_ts"]) - datetime.fromisoformat(row["slot_end_ts"])).total_seconds() / 60
        if nxt else 0
    )
    if nxt is None or nxt["slot_status"] != "OPEN" or nxt["occupied"] or nxt["held"] or total + 0.5 < row["expected_unload_min"]:
        raise SlotUnavailable(
            f"{slot_id} is too short for a {row['expected_unload_min']}-min unload and the next slot on that dock isn't free"
        )
    return nxt["slot_id"]


def _release_continuation(c: sqlite3.Connection, appointment_id: str) -> None:
    row = c.execute(
        "SELECT continuation_slot_id FROM appointments WHERE appointment_id = ?", (appointment_id,)
    ).fetchone()
    if row and row["continuation_slot_id"]:
        c.execute(
            "UPDATE appointment_slots SET slot_status = 'OPEN', block_reason = NULL "
            "WHERE slot_id = ? AND block_reason LIKE ?",
            (row["continuation_slot_id"], EXTENSION_BLOCK_PREFIX + "%"),
        )


def book_in_transaction(
    c: sqlite3.Connection,
    shipment_id: str,
    slot_id: str,
    booking_source: str,
    now: str,
    hold_id: str | None = None,
) -> dict:
    """Book (or rebook) inside an already-open transaction. Shared by
    request_appointment and coordinator swaps, which must move two trucks atomically."""
    if hold_id is not None:
        hold = c.execute("SELECT * FROM slot_holds WHERE hold_id = ?", (hold_id,)).fetchone()
        if hold is None:
            raise HoldNotFound(hold_id)
        if hold["hold_status"] != "ACTIVE":
            raise HoldNotActive(f"{hold_id} is {hold['hold_status']}")
        if hold["slot_id"] != slot_id or hold["shipment_id"] != shipment_id:
            raise HoldMismatch(hold_id)

    if c.execute("SELECT 1 FROM appointment_slots WHERE slot_id = ?", (slot_id,)).fetchone() is None:
        raise SlotNotFound(slot_id)
    problem = _slot_incompatibility(c, shipment_id, slot_id)
    if problem:
        raise SlotUnavailable(f"{slot_id}: {problem}")

    # Supersede any existing active appointment for this shipment so the
    # unique-per-shipment index doesn't reject the new insert.
    old = c.execute(
        f"""
        SELECT appointment_id FROM appointments
        WHERE shipment_id = ? AND is_current = 1
          AND appointment_status IN {ACTIVE_APPOINTMENT_STATUSES}
        """,
        (shipment_id,),
    ).fetchone()
    if old is not None:
        c.execute(
            """
            UPDATE appointments
            SET appointment_status = 'CANCELLED', is_current = 0,
                cancelled_at = ?, cancellation_reason = 'RESCHEDULED', updated_at = ?
            WHERE appointment_id = ?
            """,
            (now, now, old["appointment_id"]),
        )
        _release_continuation(c, old["appointment_id"])

    appointment_id = new_id("APT")
    try:
        # The unique index on active appointments per slot decides any race,
        # so this insert happens before the extension-slot logic below.
        c.execute(
            """
            INSERT INTO appointments
                (appointment_id, shipment_id, slot_id, appointment_status,
                 booking_source, is_current, booked_at, replaced_appointment_id, updated_at)
            VALUES (?, ?, ?, 'PENDING_CONFIRMATION', ?, 1, ?, ?, ?)
            """,
            (
                appointment_id, shipment_id, slot_id, booking_source, now,
                old["appointment_id"] if old else None, now,
            ),
        )
    except sqlite3.IntegrityError as exc:
        # ux_active_appointment_per_slot fired: someone else's transaction
        # committed a PENDING_CONFIRMATION/CONFIRMED/IN_PROGRESS row first.
        raise AppointmentConflict(f"slot {slot_id} was just taken") from exc

    continuation = _continuation_needed(c, shipment_id, slot_id)
    if continuation:
        c.execute(
            "UPDATE appointment_slots SET slot_status = 'BLOCKED', block_reason = ? WHERE slot_id = ?",
            (f"{EXTENSION_BLOCK_PREFIX}{shipment_id} ({appointment_id})", continuation),
        )
        c.execute(
            "UPDATE appointments SET continuation_slot_id = ? WHERE appointment_id = ?",
            (continuation, appointment_id),
        )

    if hold_id is not None:
        c.execute("UPDATE slot_holds SET hold_status = 'CONVERTED' WHERE hold_id = ?", (hold_id,))

    return {
        "appointment_id": appointment_id,
        "shipment_id": shipment_id,
        "slot_id": slot_id,
        "continuation_slot_id": continuation,
        "replaced_appointment_id": old["appointment_id"] if old else None,
        "appointment_status": "PENDING_CONFIRMATION",
    }


def request_appointment(
    conn: sqlite3.Connection,
    shipment_id: str,
    slot_id: str,
    hold_id: str | None = None,
    booking_source: str = "DRIVER_CHAT",
) -> dict:
    with transaction(conn) as c:
        now = now_iso()
        _expire_stale_holds(c, now)
        return book_in_transaction(c, shipment_id, slot_id, booking_source, now, hold_id=hold_id)


def get_appointment_status(conn: sqlite3.Connection, shipment_id: str) -> dict | None:
    row = conn.execute(
        f"""
        SELECT a.appointment_id, a.appointment_status, a.booked_at, a.confirmed_at,
               sl.slot_start_ts, sl.slot_end_ts, d.dock_code
        FROM appointments a
        JOIN appointment_slots sl ON sl.slot_id = a.slot_id
        JOIN docks d ON d.dock_id = sl.dock_id
        WHERE a.shipment_id = ? AND a.is_current = 1
          AND a.appointment_status IN {ACTIVE_APPOINTMENT_STATUSES}
        """,
        (shipment_id,),
    ).fetchone()
    return dict(row) if row else None


# ---------------------------------------------------------------------------
# Escalation
# ---------------------------------------------------------------------------

def escalate(conn: sqlite3.Connection, thread_id: str, reason: str) -> None:
    with transaction(conn) as c:
        row = c.execute(
            "SELECT thread_id FROM chat_threads WHERE thread_id = ?", (thread_id,)
        ).fetchone()
        if row is None:
            raise ThreadNotFound(thread_id)
        now = now_iso()
        c.execute(
            "UPDATE chat_threads SET thread_status = 'ESCALATED' WHERE thread_id = ?",
            (thread_id,),
        )
        c.execute(
            """
            INSERT INTO chat_messages
                (chat_message_id, thread_id, sender_type, message_text, message_ts, requires_human_review)
            VALUES (?, ?, 'SYSTEM', ?, ?, 1)
            """,
            (new_id("MSG"), thread_id, f"Escalated to operations: {reason}", now),
        )


# ---------------------------------------------------------------------------
# Idempotency wrapper (used by the API/agent layer around mutating tools)
# ---------------------------------------------------------------------------

def idempotent_call(conn: sqlite3.Connection, idempotency_key: str, tool_name: str, request_payload: dict, func):
    existing = conn.execute(
        "SELECT response_json FROM idempotency_keys WHERE idempotency_key = ?",
        (idempotency_key,),
    ).fetchone()
    if existing is not None:
        return json.loads(existing["response_json"])

    result = func()
    conn.execute(
        """
        INSERT INTO idempotency_keys (idempotency_key, tool_name, request_hash, response_json, created_at)
        VALUES (?, ?, ?, ?, ?)
        """,
        (idempotency_key, tool_name, json.dumps(request_payload, sort_keys=True), json.dumps(result), now_iso()),
    )
    return result
