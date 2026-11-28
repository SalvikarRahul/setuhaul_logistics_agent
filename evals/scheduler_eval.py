"""Scheduler evaluation: priority-aware plan vs first-come-first-served (FCFS).

For each random scenario, a copy of the seed DB gets realistic driver delays
(a subset of in-transit trucks report 20-240 min late, like the 15-25 exception
messages a day in the brief). Both planners then re-slot every truck that has
no appointment or will miss its slot. Nothing touches data/*.db.

    venv/bin/python evals/scheduler_eval.py                 # 200 scenarios, Jaipur
    venv/bin/python evals/scheduler_eval.py --scenarios 50 --json
    venv/bin/python evals/scheduler_eval.py --capacity-cut 0.4   # tight day: 40% of free slots lost
"""
from __future__ import annotations

import argparse
import json
import os
import random
import shutil
import statistics
import sys
import tempfile
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
SEED_DB = ROOT / "data" / "setuhaul_freight_operations.db"

METRICS = [
    ("priority_weighted_wait", "Priority-weighted wait (min)"),
    ("avg_wait_critical_high_min", "Avg wait CRITICAL+HIGH (min)"),
    ("max_wait_critical_high_min", "Max wait CRITICAL+HIGH (min)"),
    ("total_wait_min", "Total wait (min)"),
    ("unassigned", "Trucks with no slot"),
    ("next_load_conflicts", "Next-load conflicts"),
    ("specialised_dock_misuse", "Reefer/heavy dock misuse"),
]


def inject_delays(conn, rng: random.Random, facility_id: str) -> int:
    rows = conn.execute(
        """
        SELECT s.shipment_id, v.effective_eta_ts FROM shipments s
        JOIN v_latest_eta v ON v.shipment_id = s.shipment_id
        WHERE s.destination_facility_id = ? AND s.current_status IN ('IN_TRANSIT','ASSIGNED')
        """,
        (facility_id,),
    ).fetchall()
    chosen = [r for r in rows if rng.random() < 0.6]
    for i, r in enumerate(chosen):
        eta = datetime.fromisoformat(r["effective_eta_ts"]) + timedelta(minutes=rng.choice(range(20, 241, 10)))
        conn.execute(
            """
            INSERT INTO eta_updates (eta_update_id, shipment_id, source_type, declared_eta_ts, confidence_code,
                                     delay_reason_code, created_at)
            VALUES (?, ?, 'DRIVER_DECLARED', ?, 'MEDIUM', 'TRAFFIC', ?)
            """,
            (f"EVAL-{i}", r["shipment_id"], eta.strftime("%Y-%m-%dT%H:%M:%S+05:30"),
             "2099-01-01T00:00:00+05:30"),  # newest, so v_latest_eta picks it
        )
    return len(chosen)


def cut_capacity(conn, rng: random.Random, facility_id: str, fraction: float) -> None:
    """Simulate a tight day (dock outages, other carriers' bookings): block a
    random share of the facility's free slots."""
    if fraction <= 0:
        return
    free = [r["slot_id"] for r in conn.execute(
        "SELECT slot_id FROM v_slot_availability WHERE facility_id = ? AND availability_status = 'AVAILABLE'",
        (facility_id,),
    )]
    for sid in rng.sample(free, int(len(free) * fraction)):
        conn.execute("UPDATE appointment_slots SET slot_status = 'BLOCKED', block_reason = 'eval capacity cut' WHERE slot_id = ?", (sid,))


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--scenarios", type=int, default=200)
    ap.add_argument("--facility", default="FAC-JAI-01")
    ap.add_argument("--seed", type=int, default=7)
    ap.add_argument("--capacity-cut", type=float, default=0.0, help="share of free slots to block (0-0.9)")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args()

    tmp = Path(tempfile.mkdtemp(prefix="setuhaul-eval-"))
    base = tmp / "base.db"
    shutil.copyfile(SEED_DB, base)
    os.environ["SETUHAUL_DB_PATH"] = str(base)

    from app.db import get_connection
    from app.migrations import apply_migrations
    from app import scheduler as sc

    c = get_connection(); apply_migrations(c); c.close()

    rng = random.Random(args.seed)
    plan_runs, base_runs, delayed = [], [], []
    work = tmp / "work.db"
    for _ in range(args.scenarios):
        shutil.copyfile(base, work)
        os.environ["SETUHAUL_DB_PATH"] = str(work)
        conn = get_connection()
        cut_capacity(conn, rng, args.facility, args.capacity_cut)
        delayed.append(inject_delays(conn, rng, args.facility))
        plan_runs.append(sc.plan_facility(conn, args.facility)["metrics"])
        base_runs.append(sc.baseline_plan(conn, args.facility)["metrics"])
        conn.close()
    shutil.rmtree(tmp, ignore_errors=True)

    summary = {}
    for key, _label in METRICS:
        p = [m[key] for m in plan_runs]
        b = [m[key] for m in base_runs]
        summary[key] = {
            "plan_mean": round(statistics.mean(p), 2),
            "fcfs_mean": round(statistics.mean(b), 2),
            "plan_better_pct": round(100 * sum(x < y for x, y in zip(p, b)) / len(p), 1),
            "plan_worse_pct": round(100 * sum(x > y for x, y in zip(p, b)) / len(p), 1),
        }
    result = {"scenarios": args.scenarios, "facility": args.facility, "capacity_cut": args.capacity_cut,
              "avg_delayed_trucks": round(statistics.mean(delayed), 1), "metrics": summary}

    if args.json:
        print(json.dumps(result, indent=2))
        return 0
    print(f"{args.scenarios} scenarios at {args.facility}, ~{result['avg_delayed_trucks']} delayed trucks each, "
          f"{int(args.capacity_cut * 100)}% of free slots removed\n")
    print(f"{'metric':34} {'plan':>9} {'FCFS':>9} {'plan better':>12} {'plan worse':>11}")
    for key, label in METRICS:
        s = summary[key]
        print(f"{label:34} {s['plan_mean']:>9} {s['fcfs_mean']:>9} {s['plan_better_pct']:>11}% {s['plan_worse_pct']:>10}%")
    return 0


if __name__ == "__main__":
    sys.exit(main())
