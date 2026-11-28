"""Deterministic language detection for driver messages.

No LLM call: Unicode script ranges identify Indic scripts, and a small
romanised-Hindi lexicon catches Hinglish ("gaadi kharab ho gayi hai").
Ambiguous messages ("ok", "DRV001", "11:30") return None so the caller can
keep the thread's previous language instead of flip-flopping.
"""
from __future__ import annotations

import re
from dataclasses import dataclass

# code -> (English name, how the reply should be written)
LANGUAGES = {
    "en": ("English", "English"),
    "hi": ("Hindi", "Hindi in Devanagari script"),
    "hi-Latn": ("Hinglish", "Hindi written in Roman (Latin) letters, the way the driver writes it"),
    "mr": ("Marathi", "Marathi in Devanagari script"),
    "bn": ("Bengali", "Bengali in Bengali script"),
    "pa": ("Punjabi", "Punjabi in Gurmukhi script"),
    "gu": ("Gujarati", "Gujarati in Gujarati script"),
    "ta": ("Tamil", "Tamil in Tamil script"),
    "te": ("Telugu", "Telugu in Telugu script"),
    "kn": ("Kannada", "Kannada in Kannada script"),
    "ml": ("Malayalam", "Malayalam in Malayalam script"),
    "or": ("Odia", "Odia in Odia script"),
}

# Unicode blocks (inclusive). Devanagari is shared by Hindi and Marathi.
_SCRIPTS = [
    ("deva", 0x0900, 0x097F),
    ("bn", 0x0980, 0x09FF),
    ("pa", 0x0A00, 0x0A7F),
    ("gu", 0x0A80, 0x0AFF),
    ("or", 0x0B00, 0x0B7F),
    ("ta", 0x0B80, 0x0BFF),
    ("te", 0x0C00, 0x0C7F),
    ("kn", 0x0C80, 0x0CFF),
    ("ml", 0x0D00, 0x0D7F),
]

# Words that are common in Marathi but not Hindi, to split Devanagari.
_MARATHI_MARKERS = {"आहे", "नाही", "आहेत", "मला", "तुम्ही", "झाला", "झाली", "होतो", "करतो", "येतो", "उशीर"}

# Romanised Hindi function words / trucking vocabulary. Deliberately excludes
# words that are also common English ("me", "to", "the" ...).
_HINGLISH_WORDS = {
    "hai", "hain", "ho", "hoga", "hogi", "hua", "hui", "gaya", "gayi", "gai", "raha", "rahi", "rahe",
    "nahi", "nahin", "nhi", "kya", "kyu", "kyun", "kab", "kaise", "kitna", "kitne", "kitni",
    "mera", "meri", "mere", "mujhe", "hum", "humko", "aap", "aapka", "tum", "bhai", "bhaiya", "ji",
    "gaadi", "gadi", "truck", "tayar", "tyre", "puncture", "panchar", "kharab", "rasta", "raasta",
    "jam", "der", "late", "pahunch", "pahuch", "pahunchunga", "pahuchunga", "aunga", "aaunga",
    "baje", "ghanta", "ghante", "minute", "abhi", "kal", "aaj", "jaldi", "thoda", "bahut", "bohot",
    "lekin", "par", "aur", "bhi", "sirf", "wala", "wali", "karo", "karna", "kar", "kardo", "dijiye",
    "chahiye", "milega", "milegi", "slot", "dock", "theek", "thik", "accha", "acha", "haan", "han",
    "samajh", "batao", "bataiye", "pata", "chalo", "chal", "sakta", "sakte", "sakti",
}
_HINGLISH_STRONG = {"hai", "nahi", "nahin", "kya", "mujhe", "gaadi", "gadi", "kharab", "baje", "ghante",
                    "pahunch", "pahuch", "milega", "chahiye", "kitna", "abhi", "bhai", "haan", "thoda"}

_WORD = re.compile(r"[a-z]+")
_ID_PREFIXES = {"shp", "drv", "apt", "thr", "jai", "ggn", "fac", "ord", "prp", "exc"}


@dataclass(frozen=True)
class Detection:
    code: str          # key of LANGUAGES
    confidence: float  # 0..1, share of evidence behind the decision


def _script_counts(text: str) -> dict[str, int]:
    counts: dict[str, int] = {}
    for ch in text:
        cp = ord(ch)
        for name, lo, hi in _SCRIPTS:
            if lo <= cp <= hi:
                counts[name] = counts.get(name, 0) + 1
                break
        else:
            if ("a" <= ch.lower() <= "z"):
                counts["latin"] = counts.get("latin", 0) + 1
    return counts


def detect_language(text: str) -> Detection | None:
    """Return the most likely language, or None if the text has no signal."""
    if not text or not text.strip():
        return None
    counts = _script_counts(text)
    indic = {k: v for k, v in counts.items() if k != "latin"}

    if indic:
        script, n = max(indic.items(), key=lambda kv: kv[1])
        total_letters = sum(counts.values())
        confidence = n / total_letters if total_letters else 1.0
        if script == "deva":
            words = set(re.findall(r"[ऀ-ॿ]+", text))
            code = "mr" if len(words & _MARATHI_MARKERS) >= 1 else "hi"
            return Detection(code, confidence)
        return Detection(script, confidence)

    words = _WORD.findall(text.lower())
    if not words:
        return None  # digits, punctuation, emoji only
    hinglish = [w for w in words if w in _HINGLISH_WORDS]
    strong = [w for w in words if w in _HINGLISH_STRONG]
    ratio = len(hinglish) / len(words)
    if strong and (len(hinglish) >= 2 or ratio >= 0.34):
        return Detection("hi-Latn", min(1.0, 0.5 + ratio))

    # Too short or only IDs/codes (e.g. "ok", "D2", "SHP1017", "SLOT-JAI-004") -> no signal.
    id_parts = set(re.findall(r"[a-z]+(?=-?\d)|(?<=-)[a-z]+(?=-)", text.lower()))
    meaningful = [w for w in words if len(w) > 2 and w not in id_parts and w not in _ID_PREFIXES]
    if len(meaningful) < 2:
        return None
    return Detection("en", 1.0 - ratio)


def resolve_language(text: str, previous: str | None) -> str:
    """Language to reply in: the detected one if there is a clear signal,
    otherwise stick with the thread's previous language, defaulting to English."""
    detected = detect_language(text)
    if detected is not None and detected.confidence >= 0.5:
        return detected.code
    return previous or "en"


def reply_instruction(code: str) -> str:
    name, how = LANGUAGES.get(code, LANGUAGES["en"])
    return f"Reply in {how}."
