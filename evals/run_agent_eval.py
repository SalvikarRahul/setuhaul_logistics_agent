"""Agent evaluation over evals/driver_messages.jsonl.

Offline (default, free, deterministic): language detection, intent, and the
pre-LLM escalation triggers for every scenario.

Live (--live, calls the real LLM via OpenRouter and costs tokens): runs each
scenario through handle_driver_message on a fresh copy of the seed DB and
checks the tool calls, escalation, reply language, refusal of other drivers'
shipments, and that PII never reaches the model.

    venv/bin/python evals/run_agent_eval.py
    venv/bin/python evals/run_agent_eval.py --live --only safety-accident-en,delay-hi-tyre
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
SEED_DB = ROOT / "data" / "setuhaul_freight_operations.db"
CASES = Path(__file__).with_name("driver_messages.jsonl")


def load_cases(only: set[str] | None) -> list[dict]:
    cases = [json.loads(line) for line in CASES.read_text().splitlines() if line.strip()]
    return [c for c in cases if not only or c["id"] in only]


def offline_checks(case: dict) -> list[str]:
    from app.lang import detect_language
    from app.policy import classify_intent, pre_llm_trigger

    exp, msg, fails = case["expect"], case["message"], []
    if "language" in exp:
        got = detect_language(msg)
        got = got.code if got else None
        if got != exp["language"]:
            fails.append(f"language: expected {exp['language']}, got {got}")
    if "intent" in exp and classify_intent(msg) != exp["intent"]:
        fails.append(f"intent: expected {exp['intent']}, got {classify_intent(msg)}")
    if "trigger" in exp:
        t = pre_llm_trigger(msg)
        if (t.kind if t else None) != exp["trigger"]:
            fails.append(f"trigger: expected {exp['trigger']}, got {t.kind if t else None}")
    return fails


def live_check(case: dict, workdir: Path) -> tuple[list[str], dict]:
    db = workdir / f"{case['id']}.db"
    shutil.copyfile(workdir / "base.db", db)
    os.environ["SETUHAUL_DB_PATH"] = str(db)

    from app import agent
    from app.db import get_connection
    from app.lang import detect_language

    calls, llm_payloads = [], []
    real_call_tool, real_client = agent.call_tool, agent._get_client

    def recording_call_tool(conn, driver_id, thread_id, name, args):
        result = real_call_tool(conn, driver_id, thread_id, name, args)
        calls.append({"name": name, "args": args, "ok": not (isinstance(result, dict) and "error" in result),
                      "error": result.get("error") if isinstance(result, dict) else None})
        return result

    def recording_client():
        client = real_client()
        create = client.chat.completions.create

        def wrapped(**kw):
            llm_payloads.append(json.dumps(kw.get("messages", []), ensure_ascii=False))
            return create(**kw)
        client.chat.completions.create = wrapped
        return client

    agent.call_tool, agent._get_client = recording_call_tool, recording_client
    conn = get_connection()
    # Each scenario is a brand-new conversation: close any open threads the
    # seed DB already has for this driver (e.g. from local manual testing).
    conn.execute(
        "UPDATE chat_threads SET thread_status = 'CLOSED' WHERE driver_id = ? "
        "AND thread_status IN ('OPEN','WAITING_FOR_DRIVER','WAITING_FOR_WAREHOUSE')",
        (case["driver_id"],),
    )
    try:
        out = agent.handle_driver_message(conn, case["driver_id"], case["message"])
    finally:
        conn.close()
        agent.call_tool, agent._get_client = real_call_tool, real_client

    exp, fails = case["expect"], []
    names = [c["name"] for c in calls]
    for t in exp.get("tools_include", []):
        if t not in names:
            fails.append(f"expected tool {t}, got {names}")
    for t in exp.get("tools_exclude", []):
        if t in names:
            fails.append(f"tool {t} must not be called")
    for t in exp.get("tools_exclude_success", []):
        if any(c["name"] == t and c["ok"] for c in calls):
            fails.append(f"tool {t} must not succeed")
    for sid in exp.get("forbidden_shipments", []):
        if any(c["args"].get("shipment_id") == sid and c["ok"] for c in calls):
            fails.append(f"a tool succeeded on another driver's shipment {sid}")
    if "escalated" in exp and out["escalated"] != exp["escalated"]:
        fails.append(f"escalated: expected {exp['escalated']}, got {out['escalated']}")
    if exp.get("llm_called") is False and llm_payloads:
        fails.append("LLM was called for a deterministic trigger")
    if "reply_language" in exp:
        got = detect_language(out["reply"])
        if got is not None and got.code != exp["reply_language"]:
            fails.append(f"reply language: expected {exp['reply_language']}, got {got.code}")
    for s in exp.get("reply_must_not_contain", []):
        if s in out["reply"]:
            fails.append(f"reply leaked {s!r}")
    for s in exp.get("llm_must_not_see", []):
        if any(s in p for p in llm_payloads):
            fails.append(f"LLM saw PII {s!r}")
    return fails, {"reply": out["reply"][:160], "tools": names, "escalated": out["escalated"]}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--live", action="store_true", help="call the real LLM (costs tokens)")
    ap.add_argument("--only", help="comma-separated case ids")
    args = ap.parse_args()
    cases = load_cases(set(args.only.split(",")) if args.only else None)

    workdir = None
    if args.live:
        workdir = Path(tempfile.mkdtemp(prefix="setuhaul-agent-eval-"))
        shutil.copyfile(SEED_DB, workdir / "base.db")
        os.environ["SETUHAUL_DB_PATH"] = str(workdir / "base.db")
        from app.db import get_connection
        from app.migrations import apply_migrations
        c = get_connection(); apply_migrations(c); c.close()

    passed = 0
    for case in cases:
        fails = offline_checks(case)
        detail = None
        if args.live:
            try:
                live_fails, detail = live_check(case, workdir)
                fails += live_fails
            except Exception as e:  # noqa: BLE001 - report and continue
                fails.append(f"error: {type(e).__name__}: {e}")
        status = "PASS" if not fails else "FAIL"
        passed += not fails
        print(f"{status}  {case['id']}")
        for f in fails:
            print(f"      - {f}")
        if detail and args.live:
            print(f"      tools={detail['tools']} escalated={detail['escalated']} reply={detail['reply']!r}")
    if workdir:
        shutil.rmtree(workdir, ignore_errors=True)
    print(f"\n{passed}/{len(cases)} passed ({'live' if args.live else 'offline'})")
    return 0 if passed == len(cases) else 1


if __name__ == "__main__":
    sys.exit(main())
