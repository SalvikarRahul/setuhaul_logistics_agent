"""OpenAI-compatible tool (function-calling) schemas for the SetuHaul agent,
plus a dispatcher that maps a tool call onto app.service functions.

Identity fields (driver_id, thread_id) are never LLM-settable arguments --
they come from the authenticated session context established before the
agent loop starts (see app/agent.py). A driver's free-text message cannot
claim to be a different driver_id and have that trusted; only shipment_id /
slot_id / hold_id, which the model discovers via tool results, are passed
back in by the model.
"""
from __future__ import annotations

import sqlite3

from app import ops
from app import scheduler as sched
from app import service as svc
from app.errors import ServiceError

TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "list_active_shipments",
            "description": (
                "Get the current driver's profile (name) plus their active (non-completed, "
                "non-cancelled) shipments, each with destination facility name/city, vehicle "
                "registration number, and latest ETA. Call this first in every new thread -- before "
                "asking or answering anything else -- so you can open with a real, grounded summary "
                "of who the driver is and what they're hauling, and whenever it's unclear which "
                "shipment a later message refers to."
            ),
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_shipment_context",
            "description": (
                "Get the full operational picture for one shipment: destination facility, "
                "current appointment (if any), latest declared ETA, and gate/yard/dock status."
            ),
            "parameters": {
                "type": "object",
                "properties": {"shipment_id": {"type": "string"}},
                "required": ["shipment_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "record_eta_update",
            "description": (
                "Record a new arrival-time estimate declared by the driver. Use this whenever the "
                "driver reports a delay or corrects a previous estimate. declared_eta_ts must be a "
                "full ISO-8601 timestamp with +05:30 offset, e.g. 2026-08-04T19:10:00+05:30 -- "
                "compute it from the shipment's current context plus the delay the driver described; "
                "do not ask the driver to produce ISO timestamps themselves. IMPORTANT: reuse the "
                "year-month-day from the shipment's own original_eta_ts/latest_eta_ts (already in this "
                "conversation from list_active_shipments/get_shipment_context) and only adjust the "
                "time-of-day by the stated delay -- do NOT substitute today's real-world calendar date, "
                "that will produce a nonsense ETA months away from the shipment's actual timeline."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "shipment_id": {"type": "string"},
                    "declared_eta_ts": {"type": "string", "description": "ISO-8601 timestamp, +05:30 offset"},
                    "confidence_code": {"type": "string", "enum": ["LOW", "MEDIUM", "HIGH"]},
                    "delay_reason_code": {
                        "type": "string",
                        "enum": ["TRAFFIC", "BREAKDOWN", "WEATHER", "LATE_DEPARTURE", "LOADING_DELAY", "ROUTE_ISSUE", "OTHER"],
                    },
                    "note": {"type": "string", "description": "short free-text context, e.g. the driver's own words"},
                },
                "required": ["shipment_id", "declared_eta_ts"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_feasible_slots",
            "description": (
                "Get the BEST real appointment slots for a shipment, ranked by the scheduling engine (best "
                "first). Already enforces dock type, weight, refrigeration, opening hours, dock breakdowns/"
                "maintenance, unload duration (long unloads automatically use two back-to-back slots), and "
                "the driver's next shipment. Each slot has wait_min, reasons and warnings -- mention a "
                "warning to the driver if present. Never invent slot times yourself -- always call this."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "shipment_id": {"type": "string"},
                    "after_ts": {
                        "type": "string",
                        "description": "Only slots starting at/after this ISO-8601 time (e.g. driver says 'after 7 pm'). Omit to use the truck's ETA.",
                    },
                    "not_after_ts": {
                        "type": "string",
                        "description": "Driver must have FINISHED unloading by this ISO-8601 time (e.g. 'I have another pickup at 6').",
                    },
                    "limit": {"type": "integer", "default": 3},
                },
                "required": ["shipment_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "hold_slot",
            "description": (
                "Softly and temporarily reserve a slot (about 2 minutes) while the driver decides. "
                "This does NOT book the appointment. Use this when a driver shows interest in a specific "
                "option but hasn't explicitly confirmed yet, so it isn't given away mid-conversation."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "shipment_id": {"type": "string"},
                    "slot_id": {"type": "string"},
                },
                "required": ["shipment_id", "slot_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "cancel_hold",
            "description": "Release a soft hold, e.g. the driver changed their mind about an option.",
            "parameters": {
                "type": "object",
                "properties": {"hold_id": {"type": "string"}},
                "required": ["hold_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "request_appointment",
            "description": (
                "Commit to booking a slot for a shipment. This is the only action that creates a real "
                "appointment. Only call this after the driver has explicitly confirmed a specific slot "
                "(e.g. 'book it', 'take the second one') -- never on an ambiguous or implied choice. "
                "If a hold_id exists for this slot/shipment pass it along. This can fail if another "
                "driver just took the slot -- if it does, apologise briefly and re-run list_feasible_slots."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "shipment_id": {"type": "string"},
                    "slot_id": {"type": "string"},
                    "hold_id": {"type": "string"},
                },
                "required": ["shipment_id", "slot_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_appointment_status",
            "description": "Check the current booking status for a shipment, e.g. when a driver asks 'has it been confirmed?'.",
            "parameters": {
                "type": "object",
                "properties": {"shipment_id": {"type": "string"}},
                "required": ["shipment_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "request_priority_swap",
            "description": (
                "Only for HIGH or CRITICAL shipments whose best free slot is much later than needed. Asks the "
                "scheduling engine whether one of OUR OWN lower-priority trucks could be moved to give this "
                "shipment an earlier slot. It never moves anyone itself: it creates a proposal that a human "
                "coordinator must approve, and hands the thread to the coordinator. Tell the driver it is "
                "pending approval -- never say it is booked."
            ),
            "parameters": {
                "type": "object",
                "properties": {"shipment_id": {"type": "string"}},
                "required": ["shipment_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "escalate",
            "description": (
                "Hand this conversation to a human operations coordinator. Use this when there is no "
                "feasible slot, the driver reports a safety issue, stored data contradicts what the driver "
                "says, or two consecutive tool calls have failed. Do not try to invent an answer instead."
            ),
            "parameters": {
                "type": "object",
                "properties": {"reason": {"type": "string"}},
                "required": ["reason"],
            },
        },
    },
]


def _ownership_violation(conn: sqlite3.Connection, driver_id: str, arguments: dict) -> str | None:
    """Authorization gate. The model picks shipment_id / hold_id itself (and a
    driver could try to talk it into using someone else's), so every such
    argument is checked against the authenticated driver before any tool runs.
    Returns a reason string if the call must be refused, else None.
    """
    shipment_id = arguments.get("shipment_id")
    if shipment_id is not None:
        owner = conn.execute(
            "SELECT driver_id FROM shipments WHERE shipment_id = ?", (shipment_id,)
        ).fetchone()
        # Unknown IDs fall through, so the service layer returns its normal
        # ShipmentNotFound error and the model can recover.
        if owner is not None and owner["driver_id"] != driver_id:
            return f"shipment {shipment_id} does not belong to the signed-in driver"

    hold_id = arguments.get("hold_id")
    if hold_id is not None:
        owner = conn.execute(
            """
            SELECT s.driver_id FROM slot_holds h
            JOIN shipments s ON s.shipment_id = h.shipment_id
            WHERE h.hold_id = ?
            """,
            (hold_id,),
        ).fetchone()
        if owner is not None and owner["driver_id"] != driver_id:
            return f"hold {hold_id} does not belong to the signed-in driver"
    return None


def call_tool(conn: sqlite3.Connection, driver_id: str, thread_id: str, name: str, arguments: dict) -> dict:
    """Execute one tool call. Always returns a JSON-serialisable dict, never
    raises -- errors are surfaced as {"error": ...} so the model can react
    (re-list slots, ask a clarifying question, escalate) instead of the
    whole turn crashing.
    """
    try:
        denied = _ownership_violation(conn, driver_id, arguments)
        if denied:
            return {"error": "Forbidden", "message": denied}

        if name == "list_active_shipments":
            return {
                "driver": svc.get_driver_profile(conn, driver_id),
                "shipments": svc.get_driver_active_shipments(conn, driver_id),
            }

        if name == "get_shipment_context":
            ctx = svc.get_shipment_context(conn, arguments["shipment_id"])
            risk = sched.is_at_risk(conn, arguments["shipment_id"])
            ctx["slot_at_risk"] = (
                {"risk_codes": risk["risk_codes"], "risk_reasons": risk["risk_reasons"]} if risk else None
            )
            return ctx

        if name == "record_eta_update":
            result = svc.record_eta_update(
                conn,
                shipment_id=arguments["shipment_id"],
                declared_eta_ts=arguments["declared_eta_ts"],
                confidence_code=arguments.get("confidence_code", "MEDIUM"),
                delay_reason_code=arguments.get("delay_reason_code"),
                note=arguments.get("note"),
                reported_by_driver_id=driver_id,
            )
            ops.record_exception_from_eta(
                conn, driver_id, thread_id, arguments["shipment_id"], arguments["declared_eta_ts"],
                arguments.get("delay_reason_code"), arguments.get("note"),
            )
            risk = sched.is_at_risk(conn, arguments["shipment_id"])
            result["slot_at_risk"] = (
                {"risk_codes": risk["risk_codes"], "risk_reasons": risk["risk_reasons"]} if risk else None
            )
            return result

        if name == "list_feasible_slots":
            ranked = sched.rank_slots(
                conn,
                shipment_id=arguments["shipment_id"],
                after_ts=arguments.get("after_ts"),
                not_after_ts=arguments.get("not_after_ts"),
                limit=min(int(arguments.get("limit", 3) or 3), 6),
            )
            ops.set_exception_status(conn, thread_id, arguments["shipment_id"], "SLOT_OPTIONS_SHARED")
            return {"slots": [r.as_dict() for r in ranked]}

        if name == "hold_slot":
            return svc.hold_slot(
                conn,
                shipment_id=arguments["shipment_id"],
                slot_id=arguments["slot_id"],
                thread_id=thread_id,
            )

        if name == "cancel_hold":
            svc.cancel_hold(conn, arguments["hold_id"])
            return {"released": True}

        if name == "request_appointment":
            result = svc.request_appointment(
                conn,
                shipment_id=arguments["shipment_id"],
                slot_id=arguments["slot_id"],
                hold_id=arguments.get("hold_id"),
            )
            ops.set_exception_status(conn, thread_id, arguments["shipment_id"], "RESOLVED")
            return result

        if name == "request_priority_swap":
            result = ops.create_swap_proposal(conn, arguments["shipment_id"], source_thread_id=thread_id)
            if result.get("proposed"):
                svc.escalate(conn, thread_id, f"priority swap {result['proposal_id']} awaiting approval: {result['reason']}")
                ops.set_exception_status(conn, thread_id, arguments["shipment_id"], "ESCALATED")
                return {"proposed": True, "proposal_id": result["proposal_id"], "status": "PENDING_COORDINATOR_APPROVAL",
                        "summary": result["reason"]}
            return result

        if name == "get_appointment_status":
            status = svc.get_appointment_status(conn, arguments["shipment_id"])
            return status or {"appointment": None}

        if name == "escalate":
            svc.escalate(conn, thread_id, arguments["reason"])
            ops.set_exception_status(conn, thread_id, None, "ESCALATED")
            return {"escalated": True}

        return {"error": "UnknownTool", "message": f"no such tool: {name}"}

    except ServiceError as e:
        return {"error": type(e).__name__, "message": str(e)}
