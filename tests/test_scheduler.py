"""Scheduler tests against the seeded day (2026-08-04)."""
import pytest

from app import ops
from app import scheduler as sc
from app import service as svc
from app.db import get_connection
from app.errors import SlotUnavailable


@pytest.fixture()
def conn(db_path):
    c = get_connection()
    yield c
    c.close()


def test_ranked_slots_respect_eta_and_are_sorted(conn):
    s = sc.load_shipment(conn, "SHP1006")  # HIGH, ETA 11:20
    slots = sc.rank_slots(conn, "SHP1006", limit=0)
    assert slots
    assert all(x.slot_start_ts >= "2026-08-04T11:30" for x in slots)  # ETA + 10 min gate-to-dock
    assert [x.score for x in slots] == sorted(x.score for x in slots)
    assert slots[0].wait_min == 40 and s.priority == "HIGH"


def test_dock_type_refrigeration_and_heavy_rules(conn):
    assert {x.dock_type for x in sc.rank_slots(conn, "SHP1016", limit=0)} == {"HEAVY"}   # 31,000 kg
    assert {x.dock_code for x in sc.rank_slots(conn, "SHP1010", limit=0)} == {"D5"}      # reefer load


def test_broken_and_blocked_docks_are_excluded(conn):
    # D3 has a breakdown 09:15-13:00; its 09:00 slot is still OPEN in the slot table.
    slots = sc.rank_slots(conn, "SHP1003", after_ts="2026-08-04T08:00:00+05:30", limit=0)
    assert not any(x.dock_code == "D3" and x.slot_start_ts < "2026-08-04T13:00" for x in slots)


def test_reefer_load_with_dock_maintenance_has_no_slot(conn):
    # SHP1015 needs D5 after 18:30, but D5 is in planned maintenance 18:00-22:00.
    assert sc.rank_slots(conn, "SHP1015") == []


def test_long_unload_uses_two_back_to_back_slots(conn):
    slots = sc.rank_slots(conn, "SHP1005", limit=1)  # 75-min unload, 60-min slots
    assert slots and slots[0].continuation_slot_id
    assert slots[0].unload_end_ts <= slots[0].slot_end_ts


def test_driver_next_shipment_conflict_is_penalised(conn):
    # DRV006 has SHP1021 at Gurugram at 14:00; a 13:00 unload at Jaipur makes them late.
    slots = sc.rank_slots(conn, "SHP1006", limit=0)
    late = [x for x in slots if x.slot_start_ts.startswith("2026-08-04T13:00")]
    assert late and all(x.warnings for x in late)
    assert not slots[0].warnings


def test_not_after_is_a_hard_limit(conn):
    slots = sc.rank_slots(conn, "SHP1006", not_after_ts="2026-08-04T13:00:00+05:30", limit=0)
    assert slots and all(x.unload_end_ts <= "2026-08-04T13:00:00+05:30" for x in slots)


def test_find_at_risk_reasons(conn):
    risks = {r["shipment_id"]: r for r in sc.find_at_risk(conn, "FAC-JAI-01")}
    assert risks["SHP1006"]["risk_codes"] == ["LATE_ETA"]        # ETA 11:20 vs 10:00 slot
    assert "DOCK_DOWN" in risks["SHP1005"]["risk_codes"]          # D3 breakdown
    assert "SHP1013" not in risks                                  # on time
    assert list(risks)[0] in ("SHP1005", "SHP1006", "SHP1015")    # urgent first


def test_plan_never_double_books_and_ranks_priority(conn):
    plan = sc.plan_facility(conn, "FAC-JAI-01")
    used = []
    for a in plan["assignments"]:
        used.append(a["slot_id"])
        if a.get("continuation_slot_id"):
            used.append(a["continuation_slot_id"])
    assert len(used) == len(set(used))
    assert [u["shipment_id"] for u in plan["unassigned"]] == ["SHP1015"]
    assert plan["metrics"]["priority_weighted_wait"] <= sc.baseline_plan(conn, "FAC-JAI-01")["metrics"]["priority_weighted_wait"]


# ---------------------------------------------------------------------------
# Booking safety
# ---------------------------------------------------------------------------

def test_booking_rejects_incompatible_or_blocked_slots(conn):
    with pytest.raises(SlotUnavailable, match="HEAVY"):
        svc.request_appointment(conn, "SHP1016", "SLOT-JAI-004")   # heavy load, standard dock
    with pytest.raises(SlotUnavailable, match="BLOCKED"):
        svc.request_appointment(conn, "SHP1006", "SLOT-JAI-031")   # D3 breakdown block
    with pytest.raises(SlotUnavailable, match="different facility"):
        svc.request_appointment(conn, "SHP1021", "SLOT-JAI-004")   # Gurugram shipment, Jaipur slot


def test_long_unload_booking_blocks_and_releases_the_extension(conn):
    first = sc.rank_slots(conn, "SHP1005", limit=1)[0]
    appt = svc.request_appointment(conn, "SHP1005", first.slot_id)
    ext = appt["continuation_slot_id"]
    assert ext == first.continuation_slot_id
    assert conn.execute("SELECT slot_status FROM appointment_slots WHERE slot_id = ?", (ext,)).fetchone()[0] == "BLOCKED"

    second = sc.rank_slots(conn, "SHP1005", limit=1)[0]
    svc.request_appointment(conn, "SHP1005", second.slot_id)  # reschedule
    assert conn.execute("SELECT slot_status FROM appointment_slots WHERE slot_id = ?", (ext,)).fetchone()[0] == "OPEN"


# ---------------------------------------------------------------------------
# Priority swap: proposal -> coordinator approval -> both trucks moved atomically
# ---------------------------------------------------------------------------

def _squeeze_jaipur_standard_capacity(conn):
    """Leave only D1 12:00 (held by LOW SHP1017) and D2 13:00 free around midday,
    so HIGH SHP1006's best free slot is far later than SHP1017's."""
    conn.execute(
        """
        UPDATE appointment_slots SET slot_status = 'BLOCKED', block_reason = 'test squeeze'
        WHERE facility_id = 'FAC-JAI-01' AND slot_status = 'OPEN'
          AND slot_start_ts >= '2026-08-04T11:30' AND slot_start_ts < '2026-08-04T17:00'
          AND slot_id NOT IN ('SLOT-JAI-005', 'SLOT-JAI-020')
          AND slot_id NOT IN (SELECT slot_id FROM appointments
                              WHERE appointment_status IN ('PENDING_CONFIRMATION','CONFIRMED','IN_PROGRESS'))
        """
    )


def test_swap_found_for_high_priority_truck(conn):
    _squeeze_jaipur_standard_capacity(conn)
    swap = sc.find_swap(conn, "SHP1006")
    assert swap is not None
    assert swap["displaced_shipment_id"] == "SHP1017" and swap["displaced_priority"] == "LOW"
    assert swap["requested_slot"]["slot_id"] == "SLOT-JAI-005"
    assert swap["alternative_slot"]["slot_id"] == "SLOT-JAI-020"
    assert swap["wait_saved_min"] >= 30


def test_no_swap_for_low_priority_or_when_it_does_not_help(conn):
    assert sc.find_swap(conn, "SHP1017") is None   # LOW never displaces anyone
    assert sc.find_swap(conn, "SHP1006") is None   # free capacity exists: no reason to bump


def test_swap_approval_moves_both_trucks_and_messages_drivers(conn):
    _squeeze_jaipur_standard_capacity(conn)
    prop = ops.create_swap_proposal(conn, "SHP1006")
    assert prop["proposed"]
    again = ops.create_swap_proposal(conn, "SHP1006")
    assert not again["proposed"] and again["proposal_id"] == prop["proposal_id"]  # one pending per shipment

    result = ops.decide_proposal(conn, prop["proposal_id"], approve=True, decided_by="ops@test")
    assert result["proposal_status"] == "APPROVED"
    assert svc.get_appointment_status(conn, "SHP1006")["dock_code"] == "D1"
    moved = conn.execute(
        "SELECT slot_id FROM appointments WHERE shipment_id = 'SHP1017' AND is_current = 1"
    ).fetchone()["slot_id"]
    assert moved == "SLOT-JAI-020"
    for driver in ("DRV006", "DRV001"):
        assert conn.execute(
            """SELECT 1 FROM chat_messages m JOIN chat_threads t ON t.thread_id = m.thread_id
               WHERE t.driver_id = ? AND m.sender_type = 'AGENT' AND m.message_text LIKE '%operations%'""",
            (driver,),
        ).fetchone()
    with pytest.raises(ops.ProposalError):
        ops.decide_proposal(conn, prop["proposal_id"], approve=True, decided_by="ops@test")


def test_rejected_swap_changes_nothing(conn):
    _squeeze_jaipur_standard_capacity(conn)
    before = svc.get_appointment_status(conn, "SHP1017")
    prop = ops.create_swap_proposal(conn, "SHP1006")
    ops.decide_proposal(conn, prop["proposal_id"], approve=False, decided_by="ops@test", note="driver already close")
    assert svc.get_appointment_status(conn, "SHP1017") == before


# ---------------------------------------------------------------------------
# Proactive notifications
# ---------------------------------------------------------------------------

def test_notify_at_risk_posts_once_in_thread_language(conn):
    thread = ops.get_or_create_thread(conn, "DRV006")
    ops.set_thread_language_and_intent(conn, thread, "hi", "REPORT_DELAY")
    first = ops.notify_at_risk(conn, "SHP1006", created_by="ops@test")
    assert first["notified"] and first["thread_id"] == thread
    assert "स्लॉट" in first["message"]
    assert not ops.notify_at_risk(conn, "SHP1006", created_by="ops@test")["notified"]   # deduped
    assert not ops.notify_at_risk(conn, "SHP1013", created_by="ops@test")["notified"]   # not at risk
