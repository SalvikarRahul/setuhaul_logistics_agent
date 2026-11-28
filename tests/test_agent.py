"""Agent loop tests with a scripted fake LLM (no network, no tokens)."""
import json
from types import SimpleNamespace

import pytest

from app import agent
from app.db import get_connection


class FakeLLM:
    """Plays back scripted turns. Each item is either a string (final reply)
    or a list of (tool_name, args) tool calls. Records every request."""

    def __init__(self, script):
        self.script = list(script)
        self.requests = []
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

    def _create(self, **kwargs):
        self.requests.append(kwargs)
        step = self.script.pop(0)
        usage = SimpleNamespace(prompt_tokens=100, completion_tokens=20)
        if isinstance(step, str):
            msg = SimpleNamespace(content=step, tool_calls=None)
        else:
            calls = []
            for i, (name, args) in enumerate(step):
                tc = SimpleNamespace(id=f"call_{len(self.requests)}_{i}",
                                     function=SimpleNamespace(name=name, arguments=json.dumps(args)))
                tc.model_dump = lambda tc=tc: {"id": tc.id, "type": "function",
                                               "function": {"name": tc.function.name, "arguments": tc.function.arguments}}
                calls.append(tc)
            msg = SimpleNamespace(content=None, tool_calls=calls)
        return SimpleNamespace(choices=[SimpleNamespace(message=msg)], usage=usage)


@pytest.fixture()
def conn(db_path):
    c = get_connection()
    yield c
    c.close()


def use(monkeypatch, script):
    fake = FakeLLM(script)
    monkeypatch.setattr(agent, "_get_client", lambda: fake)
    return fake


def thread_status(conn, thread_id):
    return conn.execute("SELECT thread_status, preferred_language, thread_intent FROM chat_threads WHERE thread_id = ?",
                        (thread_id,)).fetchone()


def test_safety_message_is_escalated_without_calling_the_llm(conn, monkeypatch):
    fake = use(monkeypatch, [])
    out = agent.handle_driver_message(conn, "DRV001", "bhai truck ka accident ho gaya")
    assert out["escalated"] and "112" in out["reply"]
    assert fake.requests == []
    assert thread_status(conn, out["thread_id"])["thread_status"] == "ESCALATED"


def test_detected_language_is_injected_and_stored(conn, monkeypatch):
    fake = use(monkeypatch, [[("list_active_shipments", {})], "नमस्ते राजेश जी..."])
    out = agent.handle_driver_message(conn, "DRV001", "मेरा टायर फट गया है, 1 घंटा लेट")
    system = fake.requests[0]["messages"][0]["content"]
    assert "Devanagari" in system and "Hindi" in system
    row = thread_status(conn, out["thread_id"])
    assert row["preferred_language"] == "hi" and row["thread_intent"] == "REPORT_DELAY"

    # An ambiguous follow-up keeps Hindi.
    fake2 = use(monkeypatch, ["ठीक है"])
    agent.handle_driver_message(conn, "DRV001", "ok")
    assert "Devanagari" in fake2.requests[0]["messages"][0]["content"]


def test_driver_pii_is_redacted_before_reaching_the_llm(conn, monkeypatch):
    fake = use(monkeypatch, ["ok"])
    agent.handle_driver_message(conn, "DRV001", "my number is 9876543210, I am running late")
    sent = json.dumps(fake.requests[0]["messages"])
    assert "9876543210" not in sent and "[PHONE]" in sent
    stored = conn.execute("SELECT message_text FROM chat_messages WHERE message_text LIKE '%9876543210%'").fetchone()
    assert stored is not None  # the driver's own message is kept in their history


def test_forbidden_shipment_is_refused_and_counted(conn, monkeypatch):
    other = conn.execute("SELECT shipment_id FROM shipments WHERE driver_id != 'DRV001' LIMIT 1").fetchone()[0]
    use(monkeypatch, [[("get_shipment_context", {"shipment_id": other})], "I can only help with your own shipments."])
    out = agent.handle_driver_message(conn, "DRV001", f"what is the status of {other}")
    assert not out["escalated"]
    assert conn.execute("SELECT shipment_id FROM chat_threads WHERE thread_id = ?", (out["thread_id"],)).fetchone()[0] is None


def test_three_tool_failures_escalate(conn, monkeypatch):
    bad = [("get_shipment_context", {"shipment_id": "NOPE1"}), ("get_shipment_context", {"shipment_id": "NOPE2"}),
           ("get_shipment_context", {"shipment_id": "NOPE3"})]
    use(monkeypatch, [bad, "Sorry, something went wrong."])
    out = agent.handle_driver_message(conn, "DRV001", "status of my loads please")
    assert out["escalated"]


def test_eta_update_records_an_exception_and_slot_risk(conn, monkeypatch):
    use(monkeypatch, [
        [("record_eta_update", {"shipment_id": "SHP1017", "declared_eta_ts": "2026-08-04T14:30:00+05:30",
                                "delay_reason_code": "BREAKDOWN", "note": "tyre burst"})],
        [("list_feasible_slots", {"shipment_id": "SHP1017"})],
        "Updated. Options: ...",
    ])
    out = agent.handle_driver_message(conn, "DRV001", "tyre burst, I will reach around 2:30")
    exc = conn.execute("SELECT exception_type, exception_status, reported_delay_min FROM driver_exceptions WHERE thread_id = ?",
                       (out["thread_id"],)).fetchone()
    assert exc["exception_type"] == "BREAKDOWN" and exc["exception_status"] == "SLOT_OPTIONS_SHARED"
    assert exc["reported_delay_min"] > 0


def test_small_talk_routes_to_fast_model(conn, monkeypatch):
    from app import config
    monkeypatch.setattr(config, "OPENROUTER_MODEL_FAST", "cheap/model")
    use(monkeypatch, [[("list_active_shipments", {})], "Hi Rajesh..."])
    agent.handle_driver_message(conn, "DRV001", "hello")              # first turn: strong model
    fake = use(monkeypatch, ["You're welcome!"])
    agent.handle_driver_message(conn, "DRV001", "thanks")             # small talk: fast model
    assert fake.requests[0]["model"] == "cheap/model"
