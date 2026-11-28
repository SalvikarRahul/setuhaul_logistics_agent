import pytest

from app.lang import detect_language, reply_instruction, resolve_language
from app.pii import redact, redact_for_llm
from app.policy import classify_intent, fixed_reply, post_turn_trigger, pre_llm_trigger, route_model


@pytest.mark.parametrize(
    "text,code",
    [
        ("Tire damage near Neemrana, around 90 minutes late, can I get something after 7?", "en"),
        ("I am stuck in traffic", "en"),
        ("yes book it", "en"),
        ("टायर फट गया है, 90 मिनट लेट हो जाऊंगा", "hi"),
        ("मला उशीर झाला आहे", "mr"),
        ("bhai gaadi kharab ho gayi hai, 2 ghante late", "hi-Latn"),
        ("theek hai book kar do", "hi-Latn"),
        ("mera truck jam me fasa hai", "hi-Latn"),
        ("நான் 1 மணி நேரம் தாமதமாக வருவேன்", "ta"),
        ("నేను ఆలస్యంగా వస్తాను", "te"),
        ("ನಾನು ತಡವಾಗಿ ಬರುತ್ತೇನೆ", "kn"),
        ("ഞാൻ വൈകും", "ml"),
        ("ਮੈਂ ਲੇਟ ਹਾਂ", "pa"),
        ("আমি দেরি করব", "bn"),
    ],
)
def test_detect_language(text, code):
    assert detect_language(text).code == code


@pytest.mark.parametrize("text", ["ok", "DRV001", "11:30", "SHP1017 status?", "👍", "", "hi"])
def test_no_signal_returns_none(text):
    assert detect_language(text) is None


def test_language_is_sticky_on_ambiguous_messages():
    assert resolve_language("ok", "hi") == "hi"
    assert resolve_language("11:30", "ta") == "ta"
    assert resolve_language("ok", None) == "en"
    assert resolve_language("Please continue in English", "hi") == "en"  # explicit switch wins


def test_reply_instruction_names_the_script():
    assert "Devanagari" in reply_instruction("hi")
    assert "Roman" in reply_instruction("hi-Latn")
    assert reply_instruction("xx") == "Reply in English."


@pytest.mark.parametrize(
    "msg,kind",
    [
        ("truck ka accident ho gaya", "SAFETY"),
        ("मेरा एक्सीडेंट हो गया", "SAFETY"),
        ("there is smoke from the engine", "SAFETY"),
        ("I want to talk to a human", "HUMAN_REQUESTED"),
        ("kisi se baat karao", "HUMAN_REQUESTED"),
        ("tyre puncture 2 ghante late", None),
        ("firefox is slow", None),  # word boundaries: 'fire' inside a word is not a trigger
    ],
)
def test_pre_llm_triggers(msg, kind):
    t = pre_llm_trigger(msg)
    assert (t.kind if t else None) == kind


def test_fixed_replies_follow_language_with_english_fallback():
    assert "112" in fixed_reply("SAFETY", "hi")
    assert fixed_reply("SAFETY", "ta") == fixed_reply("SAFETY", "en")


def test_post_turn_triggers():
    assert post_turn_trigger(3, False).kind == "TOOL_FAILURES"
    assert post_turn_trigger(0, True).kind == "CRITICAL_AT_RISK"
    assert post_turn_trigger(1, False) is None


@pytest.mark.parametrize(
    "msg,intent",
    [("running late, traffic jam", "REPORT_DELAY"), ("I already reached the gate", "EARLY_ARRIVAL"),
     ("can I get another slot", "ASK_SLOT_OPTIONS"), ("is it booked?", "CHECK_STATUS"), ("hello", "UNKNOWN")],
)
def test_intent(msg, intent):
    assert classify_intent(msg) == intent


def test_model_routing():
    assert route_model("thanks", is_first_turn=False) == "fast"
    assert route_model("thanks", is_first_turn=True) == "strong"  # opening turn must ground in tools
    assert route_model("2 hours late, need a new slot", is_first_turn=False) == "strong"


def test_pii_redaction():
    text = "call +91 98765 43210, licence RJ14 20110012345, mail raj@x.com, truck RJ14GA1234"
    out = redact(text)
    assert "98765" not in out and "20110012345" not in out and "raj@x.com" not in out and "RJ14GA1234" not in out
    # The LLM may see the vehicle registration (the agent confirms the truck with it), never the phone.
    llm = redact_for_llm(text)
    assert "RJ14GA1234" in llm and "98765" not in llm


def test_pii_redaction_keeps_operational_ids():
    text = "ETA 11:30, 90 minutes late, slot SLOT-JAI-004, ORD-260804-004 SHP1017"
    assert redact(text) == text
