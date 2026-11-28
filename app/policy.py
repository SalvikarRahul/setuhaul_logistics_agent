"""Deterministic policy: escalation triggers, intent, and model routing.

These run BEFORE / AFTER the LLM and never depend on it. A safety report is
escalated and answered with a fixed message even if the LLM is down.
"""
from __future__ import annotations

import re
from dataclasses import dataclass

# ---------------------------------------------------------------------------
# Pre-LLM escalation triggers
# ---------------------------------------------------------------------------

_SAFETY = re.compile(
    r"\b(accident|crash(ed)?|collision|injur(ed|y)|hurt|bleeding|ambulance|hospital|fire|smoke|"
    r"police|robbe(d|ry)|theft|stolen|loot(ed)?|attack(ed)?|hijack(ed)?|overturn(ed)?|"
    r"durghatna|chot|aag|ghayal|chori|lut gay[ai])\b"
    r"|दुर्घटना|एक्सीडेंट|चोट|घायल|आग|पुलिस|चोरी|लूट|अस्पताल"
    r"|விபத்து|ప్రమాదం|ಅಪಘಾತ|അപകടം",
    re.IGNORECASE,
)

# Requires an actual request ("talk to a human", "connect me to the coordinator"),
# so "my coordinator told me 6 pm" or "I am the coordinator" do not escalate.
_HUMAN = re.compile(
    r"\b(talk|speak|connect|transfer|put)( me)? (to|with) (a |an |the |some )?(human|real person|person|"
    r"coordinator|manager|supervisor|someone|agent)\b"
    r"|\b(need|want) (a |an |the )?(human|real person|coordinator|manager|supervisor)\b"
    r"|\b(call me|someone call me|please call)\b"
    r"|\b(insaan se baat|aadmi se baat|kisi se baat|manager se baat|baat karao|call karo)\b"
    r"|इंसान से बात|किसी से बात|मैनेजर से बात|बात कराओ",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class Trigger:
    kind: str       # SAFETY | HUMAN_REQUESTED
    reason: str


def pre_llm_trigger(message: str) -> Trigger | None:
    if _SAFETY.search(message or ""):
        return Trigger("SAFETY", "driver reported a possible safety incident")
    if _HUMAN.search(message or ""):
        return Trigger("HUMAN_REQUESTED", "driver asked for a human coordinator")
    return None


# Fixed replies, so an emergency never waits on (or is worded by) the LLM.
_FIXED_REPLIES = {
    "SAFETY": {
        "en": "Are you safe? If anyone is hurt, call 112 now. I've alerted a SetuHaul coordinator, who is taking over this conversation.",
        "hi": "क्या आप सुरक्षित हैं? अगर कोई घायल है तो अभी 112 पर कॉल करें। मैंने SetuHaul कोऑर्डिनेटर को सूचित कर दिया है, वे अब आपसे बात करेंगे।",
        "hi-Latn": "Kya aap safe hain? Agar koi ghayal hai to abhi 112 par call karein. Maine SetuHaul coordinator ko bata diya hai, woh ab aapse baat karenge.",
    },
    "HUMAN_REQUESTED": {
        "en": "Sure. I've asked a SetuHaul coordinator to take over. They'll reply here shortly.",
        "hi": "ठीक है। मैंने SetuHaul कोऑर्डिनेटर को बुला लिया है, वे जल्द ही यहीं जवाब देंगे।",
        "hi-Latn": "Theek hai. Maine SetuHaul coordinator ko bula liya hai, woh jaldi yahin reply karenge.",
    },
}


def fixed_reply(kind: str, language: str) -> str:
    replies = _FIXED_REPLIES[kind]
    return replies.get(language) or replies["en"]


# ---------------------------------------------------------------------------
# Post-turn triggers
# ---------------------------------------------------------------------------

MAX_TOOL_ERRORS_PER_TURN = 3


def post_turn_trigger(tool_errors: int, critical_at_risk: bool) -> Trigger | None:
    if tool_errors >= MAX_TOOL_ERRORS_PER_TURN:
        return Trigger("TOOL_FAILURES", f"{tool_errors} tool calls failed in one turn")
    if critical_at_risk:
        return Trigger("CRITICAL_AT_RISK", "a CRITICAL-priority shipment is going to miss its slot")
    return None


# ---------------------------------------------------------------------------
# Intent (fills chat_threads.thread_intent for the coordinator console)
# ---------------------------------------------------------------------------

_INTENTS = [  # first match wins
    ("EARLY_ARRIVAL", re.compile(r"\b(early|reached|arrived|already (here|at)|jaldi pahunch|pahunch gaya)\b|पहुंच गया|जल्दी", re.I)),
    ("REPORT_DELAY", re.compile(r"\b(late|delay(ed)?|stuck|traffic|jam|break ?down|broke|puncture|tyre|tire|der|kharab|fasa)\b|देर|लेट|खराब|जाम", re.I)),
    ("CHECK_STATUS", re.compile(r"\b(status|confirm(ed)?|booked\?|is it booked|kya hua)\b", re.I)),
    ("ASK_SLOT_OPTIONS", re.compile(r"\b(slot|dock|reschedul\w*|another time|new time|book)\b|स्लॉट", re.I)),
]


def classify_intent(message: str) -> str:
    for intent, pattern in _INTENTS:
        if pattern.search(message or ""):
            return intent
    return "UNKNOWN"


# ---------------------------------------------------------------------------
# Model routing (cost): small talk -> fast model, anything operational -> strong
# ---------------------------------------------------------------------------

_SMALL_TALK = re.compile(
    r"^\s*(hi+|hello|hey|namaste|namaskar|thanks?|thank you|thx|ok(ay)?|theek hai|thik hai|"
    r"shukriya|dhanyavad|bye|good (morning|night)|haan|ji|👍|🙏)[\s.!?]*$",
    re.IGNORECASE,
)


def route_model(message: str, is_first_turn: bool) -> str:
    """'fast' for pure small talk after the opening turn, otherwise 'strong'.
    The opening turn always uses the strong model: it must call tools and
    ground the greeting in real shipment data."""
    if not is_first_turn and _SMALL_TALK.match(message or ""):
        return "fast"
    return "strong"
