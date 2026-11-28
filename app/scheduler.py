"""Deterministic rescheduling engine (no LLM).

Used two ways ("manual first, agentic second"):
  * the coordinator console (/ops/*) calls it directly, and
  * the agent calls it through the list_feasible_slots / request_priority_swap tools.

Core pieces
  rank_slots()     score every feasible slot for one shipment, best first, with reasons
  find_at_risk()   current appointments that will be missed (late ETA, dock down, no-show)
  plan_facility()  greedy multi-truck assignment: priority, then ETA, then best score
  baseline_plan()  first-come-first-served comparison (what a coordinator does by hand)
  find_swap()      would a HIGH/CRITICAL truck gain a lot by taking our own lower-priority
                   truck's slot, with the displaced truck still getting a reasonable slot?

Hard constraints (a slot is excluded): facility open hours and LAST_NEW_START_TIME,
dock type / refrigeration / weight (incl. HEAVY_DOCK_REQUIRED_KG), dock ACTIVE and no
breakdown/maintenance event overlapping the slot, slot long enough for the unload,
not occupied or held by someone else, can't start before the truck arrives, and the
driver's own "must finish by" time.

Soft constraints (score, lower is better; all in minutes):
  wait after arrival + specialised-dock penalty (don't burn REEFER/HEAVY docks on
  standard loads) + conflict penalty if unloading would make the driver late for
  their next shipment.
"""
from __future__ import annotations

import sqlite3
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta

from app.errors import ShipmentNotFound

PRIORITY_RANK = {"CRITICAL": 0, "HIGH": 1, "NORMAL": 2, "LOW": 3}
PRIORITY_WEIGHT = {"CRITICAL": 4, "HIGH": 3, "NORMAL": 2, "LOW": 1}
ACTIVE_APPT = ("PENDING_CONFIRMATION", "CONFIRMED", "IN_PROGRESS")
DOCK_DOWN_EVENTS = ("BREAKDOWN", "MAINTENANCE", "MANUAL_BLOCK")
FMT = "%Y-%m-%dT%H:%M:%S+05:30"


@dataclass
class Config:
    gate_to_dock_min: int = 10            # arrival -> earliest possible dock start
    turnaround_min: int = 60              # unload end -> driver's next shipment
    specialised_dock_penalty: int = 45    # STANDARD load on REEFER/HEAVY dock
    conflict_penalty: int = 240           # would make the driver late for their next load
    swap_min_gain_min: int = 30           # swap only if the urgent truck saves this much
    swap_max_displaced_extra_min: int = 180


DEFAULT = Config()


def _dt(ts: str) -> datetime:
    return datetime.fromisoformat(ts)


def _iso(d: datetime) -> str:
    return d.strftime(FMT)


def _minutes(a: datetime, b: datetime) -> int:
    return int(round((b - a).total_seconds() / 60))


# ---------------------------------------------------------------------------
# Data loading
# ---------------------------------------------------------------------------

@dataclass
class ShipmentInfo:
    shipment_id: str
    driver_id: str
    facility_id: str
    priority: str
    required_dock_type: str
    temp_required: bool
    load_weight_kg: int
    unload_min: int
    status: str
    eta: datetime
    appointment_id: str | None
    slot_id: str | None
    slot_start: datetime | None
    gate_in: datetime | None


def load_shipment(conn: sqlite3.Connection, shipment_id: str) -> ShipmentInfo:
    r = conn.execute(
        """
        SELECT s.shipment_id, s.driver_id, s.destination_facility_id, s.priority_code,
               s.required_dock_type, s.temperature_control_required, s.load_weight_kg,
               s.expected_unload_min, s.current_status, v.effective_eta_ts,
               v.appointment_id, v.slot_id, v.slot_start_ts, v.gate_in_ts
        FROM shipments s JOIN v_inbound_operational_state v ON v.shipment_id = s.shipment_id
        WHERE s.shipment_id = ?
        """,
        (shipment_id,),
    ).fetchone()
    if r is None:
        raise ShipmentNotFound(shipment_id)
    return ShipmentInfo(
        shipment_id=r["shipment_id"], driver_id=r["driver_id"], facility_id=r["destination_facility_id"],
        priority=r["priority_code"], required_dock_type=r["required_dock_type"],
        temp_required=bool(r["temperature_control_required"]), load_weight_kg=r["load_weight_kg"],
        unload_min=r["expected_unload_min"], status=r["current_status"], eta=_dt(r["effective_eta_ts"]),
        appointment_id=r["appointment_id"], slot_id=r["slot_id"],
        slot_start=_dt(r["slot_start_ts"]) if r["slot_start_ts"] else None,
        gate_in=_dt(r["gate_in_ts"]) if r["gate_in_ts"] else None,
    )


def _facility_rules(conn: sqlite3.Connection, facility_id: str) -> dict:
    fac = conn.execute(
        "SELECT open_time, close_time, checkin_grace_min FROM facilities WHERE facility_id = ?", (facility_id,)
    ).fetchone()
    rules = {
        r["rule_type"]: r["rule_value"]
        for r in conn.execute(
            "SELECT rule_type, rule_value FROM facility_rules WHERE facility_id = ? AND active_flag = 1",
            (facility_id,),
        )
    }
    return {
        "open_time": fac["open_time"],
        "close_time": fac["close_time"],
        "last_start": rules.get("LAST_NEW_START_TIME"),
        "heavy_kg": int(rules["HEAVY_DOCK_REQUIRED_KG"]) if "HEAVY_DOCK_REQUIRED_KG" in rules else None,
        "no_show_grace_min": int(rules.get("NO_SHOW_GRACE_MIN", fac["checkin_grace_min"])),
    }


def _slots(conn: sqlite3.Connection, facility_id: str) -> list[sqlite3.Row]:
    """Every OPEN slot at the facility with its dock and current occupant (if any)."""
    return conn.execute(
        f"""
        SELECT sl.slot_id, sl.dock_id, d.dock_code, d.dock_type, d.supports_refrigerated,
               d.max_vehicle_weight_kg, d.dock_status, sl.slot_start_ts, sl.slot_end_ts,
               a.appointment_id AS occ_appointment_id, a.shipment_id AS occ_shipment_id,
               a.appointment_status AS occ_status, os.priority_code AS occ_priority,
               (SELECT 1 FROM dock_status_events e
                 WHERE e.dock_id = sl.dock_id AND e.event_type IN {DOCK_DOWN_EVENTS}
                   AND e.event_start_ts < sl.slot_end_ts
                   AND (e.event_end_ts IS NULL OR e.event_end_ts > sl.slot_start_ts)) AS dock_down
        FROM appointment_slots sl
        JOIN docks d ON d.dock_id = sl.dock_id
        LEFT JOIN appointments a ON a.slot_id = sl.slot_id AND a.appointment_status IN {ACTIVE_APPT}
        LEFT JOIN shipments os ON os.shipment_id = a.shipment_id
        WHERE sl.facility_id = ? AND sl.slot_status = 'OPEN'
        ORDER BY sl.slot_start_ts, d.dock_code
        """,
        (facility_id,),
    ).fetchall()


def _held_by_others(conn: sqlite3.Connection, shipment_id: str, now_ts: str) -> set[str]:
    return {
        r["slot_id"]
        for r in conn.execute(
            "SELECT slot_id FROM slot_holds WHERE hold_status = 'ACTIVE' AND expires_at > ? AND shipment_id != ?",
            (now_ts, shipment_id),
        )
    }


def _next_commitment(conn: sqlite3.Connection, s: ShipmentInfo) -> tuple[str, datetime] | None:
    """The driver's next other active shipment starting after this one's ETA:
    (shipment_id, time the truck must be there = its appointment start or ETA)."""
    best = None
    for r in conn.execute(
        """
        SELECT v.shipment_id, COALESCE(v.slot_start_ts, v.effective_eta_ts) AS needed_at
        FROM v_inbound_operational_state v
        WHERE v.driver_id = ? AND v.shipment_id != ?
          AND v.current_status NOT IN ('COMPLETED','CANCELLED','IN_DOCK')
        """,
        (s.driver_id, s.shipment_id),
    ):
        t = _dt(r["needed_at"])
        if t > s.eta and (best is None or t < best[1]):
            best = (r["shipment_id"], t)
    return best


# ---------------------------------------------------------------------------
# Ranking
# ---------------------------------------------------------------------------

@dataclass
class RankedSlot:
    slot_id: str
    dock_code: str
    dock_type: str
    slot_start_ts: str
    slot_end_ts: str
    unload_end_ts: str
    wait_min: int
    score: int
    reasons: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    occupied_by: str | None = None  # set only when ranking with treat_as_free
    continuation_slot_id: str | None = None  # 2nd back-to-back slot for long unloads

    def as_dict(self) -> dict:
        d = asdict(self)
        for k in ("occupied_by", "continuation_slot_id"):
            if d[k] is None:
                d.pop(k)
        return d


def rank_slots(
    conn: sqlite3.Connection,
    shipment_id: str,
    after_ts: str | None = None,
    not_after_ts: str | None = None,
    limit: int = 5,
    exclude_slot_ids: set[str] | frozenset = frozenset(),
    treat_as_free: set[str] | frozenset = frozenset(),
    now_ts: str | None = None,
    cfg: Config = DEFAULT,
    shipment: ShipmentInfo | None = None,
) -> list[RankedSlot]:
    """Best feasible slots for one shipment.

    after_ts      earliest acceptable start (defaults to ETA + gate-to-dock buffer)
    not_after_ts  the driver must have finished unloading by this time (hard)
    treat_as_free slot_ids whose current occupant may be moved (planning/swaps)
    """
    from app.service import now_iso

    s = shipment or load_shipment(conn, shipment_id)
    rules = _facility_rules(conn, s.facility_id)
    now_ts = now_ts or now_iso()
    held = _held_by_others(conn, s.shipment_id, now_ts)
    arrival = s.eta + timedelta(minutes=cfg.gate_to_dock_min)
    earliest = max(_dt(after_ts), arrival) if after_ts else arrival
    deadline = _dt(not_after_ts) if not_after_ts else None
    nxt = _next_commitment(conn, s)

    need_type = s.required_dock_type
    if rules["heavy_kg"] is not None and s.load_weight_kg > rules["heavy_kg"]:
        need_type = "HEAVY"

    rows = _slots(conn, s.facility_id)
    by_dock_start = {(r["dock_id"], r["slot_start_ts"]): r for r in rows}

    def usable(r) -> bool:
        sid = r["slot_id"]
        if sid in exclude_slot_ids or sid in held:
            return False
        if r["occ_appointment_id"] and r["occ_shipment_id"] != s.shipment_id and sid not in treat_as_free:
            return False
        return r["dock_status"] == "ACTIVE" and not r["dock_down"]

    out: list[RankedSlot] = []
    for r in rows:
        sid = r["slot_id"]
        if not usable(r):
            continue
        if need_type != "ANY" and r["dock_type"] != need_type:
            continue
        if s.temp_required and not r["supports_refrigerated"]:
            continue
        if r["max_vehicle_weight_kg"] < s.load_weight_kg:
            continue
        start, end = _dt(r["slot_start_ts"]), _dt(r["slot_end_ts"])
        hhmm = r["slot_start_ts"][11:16]
        if not (rules["open_time"] <= hhmm < rules["close_time"]):
            continue
        if rules["last_start"] and hhmm > rules["last_start"]:
            continue
        continuation = None
        if _minutes(start, end) < s.unload_min:
            follow = by_dock_start.get((r["dock_id"], r["slot_end_ts"]))
            if follow is None or not usable(follow) or _minutes(start, _dt(follow["slot_end_ts"])) < s.unload_min:
                continue
            continuation = follow
        if start < earliest:
            continue
        unload_end = start + timedelta(minutes=s.unload_min)
        if deadline and unload_end > deadline:
            continue

        wait = _minutes(s.eta, start)
        score, reasons, warnings = wait, [f"starts {wait} min after your ETA"], []
        if continuation is not None:
            score += 5  # consumes a second slot; prefer a single long slot when equal
            reasons.append(f"{s.unload_min}-min unload uses two back-to-back slots on {r['dock_code']}")
        if need_type in ("ANY", "STANDARD") and r["dock_type"] in ("REEFER", "HEAVY"):
            score += cfg.specialised_dock_penalty
            reasons.append(f"uses a {r['dock_type']} dock a standard load doesn't need")
        if nxt is not None:
            must_leave = nxt[1] - timedelta(minutes=cfg.turnaround_min)
            if unload_end > must_leave:
                score += cfg.conflict_penalty
                late_by = _minutes(must_leave, unload_end)
                warnings.append(f"would make the driver ~{late_by} min late for next shipment {nxt[0]}")
        out.append(RankedSlot(
            slot_id=sid, dock_code=r["dock_code"], dock_type=r["dock_type"],
            slot_start_ts=r["slot_start_ts"],
            slot_end_ts=continuation["slot_end_ts"] if continuation is not None else r["slot_end_ts"],
            unload_end_ts=_iso(unload_end),
            wait_min=wait, score=score, reasons=reasons, warnings=warnings,
            occupied_by=r["occ_shipment_id"] if (r["occ_appointment_id"] and sid in treat_as_free) else None,
            continuation_slot_id=continuation["slot_id"] if continuation is not None else None,
        ))

    out.sort(key=lambda x: (x.score, x.slot_start_ts, x.dock_code))
    return out[:limit] if limit else out


# ---------------------------------------------------------------------------
# At-risk detection
# ---------------------------------------------------------------------------

def find_at_risk(conn: sqlite3.Connection, facility_id: str | None = None, as_of: str | None = None) -> list[dict]:
    """Current appointments that are going to be missed.

    LATE_ETA       effective ETA is after slot start + the facility's no-show grace
    DOCK_DOWN      the booked dock has a breakdown/maintenance event during the slot
    NO_SHOW_RISK   (only with as_of) the grace period has passed and the truck hasn't gated in
    """
    rows = conn.execute(
        f"""
        SELECT v.shipment_id, v.driver_id, v.destination_facility_id AS facility_id, v.priority_code,
               v.current_status, v.effective_eta_ts, v.appointment_id, v.slot_id, v.slot_start_ts,
               v.slot_end_ts, v.planned_dock_code, v.gate_in_ts, v.queue_state,
               (SELECT e.reason FROM dock_status_events e
                  JOIN appointment_slots sl ON sl.slot_id = v.slot_id
                 WHERE e.dock_id = sl.dock_id AND e.event_type IN {DOCK_DOWN_EVENTS}
                   AND e.event_start_ts < sl.slot_end_ts
                   AND (e.event_end_ts IS NULL OR e.event_end_ts > sl.slot_start_ts)) AS dock_down_reason
        FROM v_inbound_operational_state v
        WHERE v.appointment_id IS NOT NULL
          AND v.current_status NOT IN ('COMPLETED','CANCELLED','IN_DOCK')
          AND (:fac IS NULL OR v.destination_facility_id = :fac)
        ORDER BY v.slot_start_ts
        """,
        {"fac": facility_id},
    ).fetchall()

    grace_cache: dict[str, int] = {}
    out = []
    for r in rows:
        fac = r["facility_id"]
        if fac not in grace_cache:
            grace_cache[fac] = _facility_rules(conn, fac)["no_show_grace_min"]
        grace = grace_cache[fac]
        start, eta = _dt(r["slot_start_ts"]), _dt(r["effective_eta_ts"])
        reasons = []
        late_by = _minutes(start, eta)
        if r["gate_in_ts"] is None and late_by > grace:
            reasons.append(("LATE_ETA", f"ETA {r['effective_eta_ts'][11:16]} is {late_by} min after the "
                                        f"{r['slot_start_ts'][11:16]} slot (grace {grace} min)"))
        if r["dock_down_reason"]:
            reasons.append(("DOCK_DOWN", f"dock {r['planned_dock_code']} unavailable: {r['dock_down_reason']}"))
        if as_of and r["gate_in_ts"] is None and _dt(as_of) > start + timedelta(minutes=grace):
            reasons.append(("NO_SHOW_RISK", f"not gated in {_minutes(start, _dt(as_of))} min after slot start"))
        if not reasons:
            continue
        out.append({
            "shipment_id": r["shipment_id"], "driver_id": r["driver_id"], "facility_id": fac,
            "priority_code": r["priority_code"], "current_status": r["current_status"],
            "appointment_id": r["appointment_id"], "slot_id": r["slot_id"],
            "slot_start_ts": r["slot_start_ts"], "planned_dock_code": r["planned_dock_code"],
            "effective_eta_ts": r["effective_eta_ts"], "late_by_min": max(late_by, 0),
            "risk_codes": [c for c, _ in reasons], "risk_reasons": [t for _, t in reasons],
        })
    out.sort(key=lambda x: (PRIORITY_RANK.get(x["priority_code"], 9), x["slot_start_ts"]))
    return out


def is_at_risk(conn: sqlite3.Connection, shipment_id: str) -> dict | None:
    s = load_shipment(conn, shipment_id)
    return next((r for r in find_at_risk(conn, s.facility_id) if r["shipment_id"] == shipment_id), None)


# ---------------------------------------------------------------------------
# Multi-truck planning
# ---------------------------------------------------------------------------

def _needs_slot(conn: sqlite3.Connection, facility_id: str) -> list[ShipmentInfo]:
    """Active inbound shipments at the facility that have no current appointment
    or whose appointment is at risk."""
    at_risk = {r["shipment_id"] for r in find_at_risk(conn, facility_id)}
    ids = [
        r["shipment_id"]
        for r in conn.execute(
            """
            SELECT v.shipment_id FROM v_inbound_operational_state v
            WHERE v.destination_facility_id = ?
              AND v.current_status NOT IN ('COMPLETED','CANCELLED','IN_DOCK')
              AND (v.appointment_id IS NULL OR v.shipment_id IN (SELECT value FROM json_each(?)))
            """,
            (facility_id, __import__("json").dumps(sorted(at_risk))),
        )
    ]
    return [load_shipment(conn, i) for i in ids]


def _plan(conn, facility_id, order_key, use_scoring: bool, cfg: Config) -> dict:
    needing = sorted(_needs_slot(conn, facility_id), key=order_key)
    # Slots held by trucks we're re-planning are free to reassign.
    freed = {s.slot_id for s in needing if s.slot_id}
    taken: set[str] = set()
    assignments, unassigned = [], []
    for s in needing:
        options = rank_slots(conn, s.shipment_id, limit=0, exclude_slot_ids=taken,
                             treat_as_free=freed, cfg=cfg, shipment=s)
        if not use_scoring:  # baseline: simply the earliest feasible slot
            options.sort(key=lambda x: (x.slot_start_ts, x.dock_code))
        if not options:
            unassigned.append({"shipment_id": s.shipment_id, "priority_code": s.priority,
                               "reason": "no feasible slot today"})
            continue
        best = options[0]
        taken.add(best.slot_id)
        if best.continuation_slot_id:
            taken.add(best.continuation_slot_id)
        assignments.append({
            "shipment_id": s.shipment_id, "driver_id": s.driver_id, "priority_code": s.priority,
            "effective_eta_ts": _iso(s.eta), "current_slot_id": s.slot_id,
            **best.as_dict(),
        })
    return {"facility_id": facility_id, "assignments": assignments, "unassigned": unassigned,
            "metrics": plan_metrics(assignments, unassigned)}


def plan_facility(conn: sqlite3.Connection, facility_id: str, cfg: Config = DEFAULT) -> dict:
    """Priority-aware greedy plan: CRITICAL first, then by ETA; each takes its best-scored slot."""
    return _plan(conn, facility_id, lambda s: (PRIORITY_RANK.get(s.priority, 9), s.eta), True, cfg)


def baseline_plan(conn: sqlite3.Connection, facility_id: str, cfg: Config = DEFAULT) -> dict:
    """First-come-first-served by ETA, earliest feasible slot (manual coordinator baseline)."""
    return _plan(conn, facility_id, lambda s: (s.eta, s.shipment_id), False, cfg)


def plan_metrics(assignments: list[dict], unassigned: list[dict]) -> dict:
    def avg(xs):
        return round(sum(xs) / len(xs), 1) if xs else 0.0

    urgent = [a["wait_min"] for a in assignments if a["priority_code"] in ("CRITICAL", "HIGH")]
    return {
        "assigned": len(assignments),
        "unassigned": len(unassigned),
        "total_wait_min": sum(a["wait_min"] for a in assignments),
        "priority_weighted_wait": sum(a["wait_min"] * PRIORITY_WEIGHT.get(a["priority_code"], 1) for a in assignments),
        "avg_wait_critical_high_min": avg(urgent),
        "max_wait_critical_high_min": max(urgent) if urgent else 0,
        "next_load_conflicts": sum(1 for a in assignments if a["warnings"]),
        "specialised_dock_misuse": sum(1 for a in assignments if any("dock a standard load" in r for r in a["reasons"])),
    }


# ---------------------------------------------------------------------------
# Priority swaps (human approval required)
# ---------------------------------------------------------------------------

def find_swap(conn: sqlite3.Connection, shipment_id: str, cfg: Config = DEFAULT) -> dict | None:
    """For a HIGH/CRITICAL shipment: is there a slot held by our own LOWER-priority
    truck (not yet at the gate) that saves >= swap_min_gain_min, where the displaced
    truck still gets a slot within swap_max_displaced_extra_min of its current one?"""
    s = load_shipment(conn, shipment_id)
    if s.priority not in ("CRITICAL", "HIGH"):
        return None

    best_free = rank_slots(conn, s.shipment_id, limit=1, cfg=cfg, shipment=s)
    free_score = best_free[0].score if best_free else None

    movable = {}
    for r in _slots(conn, s.facility_id):
        if not r["occ_appointment_id"] or r["occ_shipment_id"] == s.shipment_id:
            continue
        if r["occ_status"] == "IN_PROGRESS":
            continue
        if PRIORITY_RANK.get(r["occ_priority"], 9) <= PRIORITY_RANK[s.priority]:
            continue  # only displace strictly lower priority
        occ = load_shipment(conn, r["occ_shipment_id"])
        if occ.gate_in is not None:
            continue  # already at the gate: don't bump a truck that's physically here
        movable[r["slot_id"]] = occ

    if not movable:
        return None
    candidates = rank_slots(conn, s.shipment_id, limit=0, treat_as_free=set(movable), cfg=cfg, shipment=s)
    for c in candidates:
        if c.slot_id not in movable or (c.continuation_slot_id and c.continuation_slot_id in movable):
            continue  # a swap displaces exactly one truck
        gain = (free_score - c.score) if free_score is not None else 10_000
        if gain < cfg.swap_min_gain_min:
            break  # candidates are sorted; later ones only gain less
        displaced = movable[c.slot_id]
        blocked = {c.slot_id} | ({c.continuation_slot_id} if c.continuation_slot_id else set())
        alt = rank_slots(conn, displaced.shipment_id, limit=1, exclude_slot_ids=blocked, cfg=cfg, shipment=displaced)
        if not alt:
            continue
        extra = _minutes(displaced.slot_start, _dt(alt[0].slot_start_ts)) if displaced.slot_start else alt[0].wait_min
        if extra > cfg.swap_max_displaced_extra_min:
            continue
        return {
            "requesting_shipment_id": s.shipment_id,
            "requesting_priority": s.priority,
            "requested_slot": c.as_dict(),
            "displaced_shipment_id": displaced.shipment_id,
            "displaced_priority": displaced.priority,
            "displaced_appointment_id": displaced.appointment_id,
            "alternative_slot": alt[0].as_dict(),
            "wait_saved_min": gain if free_score is not None else None,
            "displaced_extra_wait_min": max(extra, 0),
            "best_free_slot": best_free[0].as_dict() if best_free else None,
        }
    return None
