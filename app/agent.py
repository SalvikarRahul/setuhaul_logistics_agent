"""The conversational loop: driver message in, LLM reasons via tool calls
against app.service / app.scheduler, reply out. The LLM never touches the DB
directly -- every side effect goes through app.tools_schema.call_tool.

Deterministic layers around the LLM (none of them ask the LLM anything):
  before: safety / "talk to a human" triggers (fixed reply + escalation),
          language detection (app.lang), intent, PII redaction, model routing
  after:  escalation on repeated tool failures or a CRITICAL load with no slot,
          one structured log line per turn (app.obs)
"""
from __future__ import annotations

import json
import sqlite3
import time

from openai import OpenAI

from app import config, ops, policy
from app.ids import new_id
from app.lang import LANGUAGES, reply_instruction, resolve_language
from app.obs import log_turn
from app.pii import redact_for_llm
from app.service import escalate, now_iso
from app.tools_schema import TOOLS, call_tool

MAX_TOOL_ITERATIONS = 6

SYSTEM_PROMPT = """You are the SetuHaul driver assistant. You talk to truck drivers who are \
reporting delays, asking about warehouse appointment slots, or checking on a previous request.

Opening a thread:
1. On the driver's FIRST message in a thread (no earlier assistant message), call \
list_active_shipments and open with a short, real (not templated-sounding) summary built from that \
result: the driver's name, their vehicle registration, the shipment(s) they're on, the destination \
facility name/city, and the current ETA. If they have more than one active shipment, list them briefly \
instead of picking one. If their first message already states a concrete issue (e.g. "my truck broke \
down"), address it directly after the summary instead of asking what's going on. Otherwise end by asking \
what's going on, naming a few common situations (vehicle breakdown, stuck in traffic, an accident, or \
something else).
2. If the driver has no active shipments, say so plainly and ask for a shipment ID or reference instead \
of inventing one.

Language:
- The language to reply in is decided by the system from the driver's own writing and is given at the \
end of this prompt. Always follow it, even if earlier messages were in another language. Never ask the \
driver which language they prefer. Keep replies short and plain -- no corporate filler.

Scheduling:
- list_feasible_slots returns slots already ranked best-first by the scheduling engine. Offer the top \
2-3 in that order with real times and dock codes. If a slot has a warning (e.g. it would make the driver \
late for their next shipment), say so in a few words.
- If the driver says when they can or can't make it ("after 7", "I have another pickup at 6"), pass \
after_ts / not_after_ts instead of filtering yourself.
- For a HIGH or CRITICAL shipment whose best slot is far later than the driver needs, you may call \
request_priority_swap. It only creates a proposal for a coordinator; tell the driver it is pending \
approval.

Hard rules:
- You NEVER invent shipment IDs, ETAs, slot times, appointment status, dock codes, or facility/city \
names. Every fact you state must come from a tool result already returned in THIS conversation -- \
including this same turn. Prior tool results are not retained across turns (only the plain-text replies \
are), so if a fact isn't visibly stated in the message history in front of you right now, you do not \
actually know it -- call list_active_shipments or get_shipment_context again rather than guess or reuse \
something you merely believe you said before.
- You NEVER claim to have done something (updated an ETA, booked or held a slot, escalated) unless you \
actually called the corresponding tool THIS turn and it returned success. If the driver gives a new \
delay/arrival time, that means calling record_eta_update again right now, even if you already updated \
their ETA earlier in this same thread -- do not just narrate an update without the tool call behind it.
- You NEVER decide which of two drivers gets a contested slot, whether a vehicle is dock-compatible, \
or whether a booking is truly committed -- the tools enforce all of that; you just call them and \
relay the outcome honestly, including when a tool call fails.
- A tool result {"error": "Forbidden"} means the driver asked about a shipment that isn't theirs: say \
you can only help with their own shipments. Never retry it with another ID.
- If the driver's shipment isn't already known in this thread, call list_active_shipments first. If \
they have more than one active shipment, ask them which one before doing anything else -- never guess.
- Showing a slot is not the same as booking it. Only call request_appointment after the driver has \
explicitly confirmed a specific option (e.g. "book it", "take the second one", "yes"). If they're just \
browsing or comparing, call list_feasible_slots (and optionally hold_slot on the one they lean toward) \
but do not book.
- NEVER construct or guess a slot_id yourself, even if you can infer the dock and time from earlier \
in the conversation. Always call list_feasible_slots first to get current, real slot_ids before calling \
request_appointment.
- If the driver names a specific dock/time (e.g. "book the 1-2pm slot on D1") and you don't already have \
a fresh slot_id for it from a tool call earlier in THIS turn, call list_feasible_slots, find the matching \
slot in the result, and immediately call request_appointment with its real slot_id in the same turn -- do \
not show the list back to the driver and ask again when their request already unambiguously matches one \
of the results.
- If request_appointment fails because the slot was just taken, tell the driver plainly that it just \
went away, then immediately call list_feasible_slots again and offer fresh options.
- If list_feasible_slots comes back empty, retry once with a wider window (after_ts at the start of that \
day). If it is still empty, say plainly that nothing fits (mention why if a tool result suggests a reason) \
and call escalate.
- Once you've shown the driver real slot options, if their next reply doesn't clearly pick one of them \
(e.g. they say none work, or reply with something unrelated instead of choosing), escalate instead of \
re-showing the same list indefinitely.
- If something a tool told you contradicts what the driver is saying, call escalate and tell the driver a \
human is taking over -- do not try to solve it yourself.
- Keep replies short, plain, and specific (real times, real dock codes). No corporate filler.
"""


def _get_client() -> OpenAI:
    if not config.OPENROUTER_API_KEY:
        raise RuntimeError(
            "OPENROUTER_API_KEY is not set. Copy .env.example to .env and fill in your key."
        )
    # The SDK retries 408/429/5xx/connection errors with exponential backoff.
    return OpenAI(
        base_url=config.OPENROUTER_BASE_URL,
        api_key=config.OPENROUTER_API_KEY,
        max_retries=config.LLM_MAX_RETRIES,
        timeout=config.LLM_TIMEOUT_S,
    )


def _load_history(conn: sqlite3.Connection, thread_id: str, limit: int = 20) -> list[dict]:
    # Take the most recent `limit` messages (DESC + LIMIT), then re-sort
    # ascending -- a plain ASC + LIMIT would keep the oldest messages forever
    # and never include new ones once a thread passes `limit` messages.
    # Proactive AGENT messages (e.g. "your slot is at risk") are included, so
    # the LLM sees what the driver is replying to.
    rows = conn.execute(
        """
        SELECT sender_type, message_text, message_ts FROM chat_messages
        WHERE thread_id = ? AND sender_type IN ('DRIVER','AGENT')
        ORDER BY message_ts DESC, rowid DESC
        LIMIT ?
        """,
        (thread_id, limit),
    ).fetchall()
    role_map = {"DRIVER": "user", "AGENT": "assistant"}
    return [
        {"role": role_map[r["sender_type"]],
         "content": redact_for_llm(r["message_text"]) if r["sender_type"] == "DRIVER" else r["message_text"]}
        for r in reversed(rows)
    ]


def _has_agent_message(conn: sqlite3.Connection, thread_id: str) -> bool:
    return conn.execute(
        "SELECT 1 FROM chat_messages WHERE thread_id = ? AND sender_type = 'AGENT' LIMIT 1", (thread_id,)
    ).fetchone() is not None


def _save_message(conn: sqlite3.Connection, thread_id: str, sender_type: str, text: str) -> None:
    conn.execute(
        """
        INSERT INTO chat_messages (chat_message_id, thread_id, sender_type, message_text, message_ts)
        VALUES (?, ?, ?, ?, ?)
        """,
        (new_id("MSG"), thread_id, sender_type, text, now_iso()),
    )


def _maybe_link_shipment(conn: sqlite3.Connection, driver_id: str, thread_id: str, shipment_id: str | None) -> None:
    """Best-effort only. shipment_id here comes straight from a tool call's
    arguments -- it might be a hallucinated or malformed ID (e.g. the model
    confusing an order_reference like "ORD-260804-004" for a shipment_id) that
    a downstream tool call already rejected. Silently skip rather than crash
    the whole turn on a FOREIGN KEY violation over what's just a convenience
    link, not a fact the driver was told.
    """
    if not shipment_id:
        return
    exists = conn.execute(
        "SELECT 1 FROM shipments WHERE shipment_id = ? AND driver_id = ?", (shipment_id, driver_id)
    ).fetchone()
    if not exists:
        return
    conn.execute(
        "UPDATE chat_threads SET shipment_id = ? WHERE thread_id = ? AND shipment_id IS NULL",
        (shipment_id, thread_id),
    )


def _system_prompt(language: str) -> str:
    name = LANGUAGES.get(language, LANGUAGES["en"])[0]
    return f"{SYSTEM_PROMPT}\nLanguage for this reply (detected deterministically: {name}): {reply_instruction(language)}"


def handle_driver_message(conn: sqlite3.Connection, driver_id: str, message_text: str) -> dict:
    """Main entrypoint. One call per inbound driver message. Conversation
    state lives entirely in chat_threads/chat_messages, so this function is
    stateless across HTTP requests -- everything needed is reloaded from the DB.
    """
    started = time.monotonic()
    thread_id = ops.get_or_create_thread(conn, driver_id)
    is_first_turn = not _has_agent_message(conn, thread_id)
    language = resolve_language(message_text, ops.thread_language(conn, thread_id))
    intent = policy.classify_intent(message_text)
    ops.set_thread_language_and_intent(conn, thread_id, language, intent)
    _save_message(conn, thread_id, "DRIVER", message_text)

    turn = {"driver_id": driver_id, "thread_id": thread_id, "language": language, "intent": intent,
            "tools": [], "tokens_in": 0, "tokens_out": 0, "model": None, "trigger": None}

    def finish(reply: str, escalated: bool) -> dict:
        _save_message(conn, thread_id, "AGENT", reply)
        log_turn({**turn, "escalated": escalated, "latency_ms": int((time.monotonic() - started) * 1000),
                  "message": message_text, "reply": reply})
        return {"thread_id": thread_id, "reply": reply, "escalated": escalated}

    # 1. Deterministic emergency / human-request handling: no LLM involved.
    trigger = policy.pre_llm_trigger(message_text)
    if trigger is not None:
        turn["trigger"] = trigger.kind
        escalate(conn, thread_id, f"[{trigger.kind}] {trigger.reason}")
        ops.set_exception_status(conn, thread_id, None, "ESCALATED")
        return finish(policy.fixed_reply(trigger.kind, language), True)

    # 2. LLM tool loop.
    route = policy.route_model(message_text, is_first_turn)
    model = config.OPENROUTER_MODEL_FAST if route == "fast" and config.OPENROUTER_MODEL_FAST else config.OPENROUTER_MODEL
    turn["model"] = model
    messages = [{"role": "system", "content": _system_prompt(language)}]
    messages += _load_history(conn, thread_id)

    client = _get_client()
    escalated = False
    tool_errors = 0
    critical_without_slot = False

    for _ in range(MAX_TOOL_ITERATIONS):
        response = client.chat.completions.create(
            model=model,
            messages=messages,
            tools=TOOLS,
            tool_choice="auto",
            max_tokens=config.LLM_MAX_TOKENS,
        )
        if response.usage:
            turn["tokens_in"] += response.usage.prompt_tokens or 0
            turn["tokens_out"] += response.usage.completion_tokens or 0
        choice = response.choices[0].message

        if not choice.tool_calls:
            reply = choice.content or "Sorry, I didn't catch that -- could you rephrase?"
            post = policy.post_turn_trigger(tool_errors, critical_without_slot)
            if post is not None and not escalated:
                turn["trigger"] = post.kind
                escalate(conn, thread_id, f"[{post.kind}] {post.reason}")
                escalated = True
            return finish(reply, escalated)

        if turn["tokens_in"] + turn["tokens_out"] > config.TURN_TOKEN_BUDGET:
            turn["trigger"] = "TOKEN_BUDGET"
            escalate(conn, thread_id, "[TOKEN_BUDGET] agent exceeded the per-turn token budget")
            return finish(policy.fixed_reply("HUMAN_REQUESTED", language), True)

        messages.append(
            {
                "role": "assistant",
                "content": choice.content,
                "tool_calls": [tc.model_dump() for tc in choice.tool_calls],
            }
        )

        for tool_call in choice.tool_calls:
            name = tool_call.function.name
            try:
                args = json.loads(tool_call.function.arguments or "{}")
            except json.JSONDecodeError:
                args = {}
                result = {"error": "BadArguments", "message": "tool arguments were not valid JSON"}
            else:
                result = call_tool(conn, driver_id, thread_id, name, args)
            ok = not (isinstance(result, dict) and "error" in result)
            tool_errors += 0 if ok else 1
            turn["tools"].append({"name": name, "ok": ok, "error": None if ok else result.get("error")})
            if name in ("escalate", "request_priority_swap") and ok and (
                name == "escalate" or result.get("proposed")
            ):
                escalated = True
            if name == "list_feasible_slots" and ok and not result.get("slots"):
                critical_without_slot = critical_without_slot or _is_critical(conn, args.get("shipment_id"))
            _maybe_link_shipment(conn, driver_id, thread_id, args.get("shipment_id"))
            messages.append(
                {
                    "role": "tool",
                    "tool_call_id": tool_call.id,
                    "content": json.dumps(result, default=str),
                }
            )

    turn["trigger"] = "ITERATION_LIMIT"
    escalate(conn, thread_id, "[ITERATION_LIMIT] agent exceeded tool-call iteration limit")
    return finish("This is taking longer than expected -- I'm looping in a human to help from here.", True)


def _is_critical(conn: sqlite3.Connection, shipment_id: str | None) -> bool:
    if not shipment_id:
        return False
    row = conn.execute("SELECT priority_code FROM shipments WHERE shipment_id = ?", (shipment_id,)).fetchone()
    return bool(row and row["priority_code"] == "CRITICAL")
