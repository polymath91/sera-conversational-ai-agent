"""Speech understanding and language stability helpers (Phase 2.1).

Phase 1/2 problems this module addresses:

- ``Chrome`` / ``Opera`` / ``Flipkart`` / ``YouTube`` / ``VS Code`` / ``Python``
  were frequently transcribed as similar-sounding words, so intent resolution
  picked the wrong app or opened the wrong site.
- The Live API was configured with automatic detection only, and the persona
  instruction did not forbid unrelated language switches.

Fixes, all lightweight and local (no second speech model):

1. Language hints for the Gemini Live input transcription: English (India)
   and Telugu are declared as the languages present, so the server does not
   drift into unrelated languages. Hints can be overridden in Settings.
2. A small ``custom_vocabulary`` list biases the server ASR towards Cera's
   domain terms (app names, websites, brands).
3. Contextual normalization of the *downstream* text (entity aliases), so a
   near-miss like "flip kart" still resolves to Flipkart before any action.
4. Conservative query cleaning and an ambiguity gate: a garbled fragment is
   never silently replaced with a different query.
5. A script detector used by tests/diagnostics to prove that unrelated
   language output is flagged rather than accepted silently.
"""

from __future__ import annotations

import re
import unicodedata
from typing import Iterable, Optional

# Languages declared as present in the live audio. "en-IN" and "te-IN" are
# BCP-47 codes; the Live API treats these as hints, not a lock, so genuine
# code-switching still works.
DEFAULT_LANGUAGE_CODES = ("en-IN", "te-IN")

# Domain vocabulary that the server ASR should prefer. Deliberately short:
# a long list dilutes the bias and slows setup.
CORE_VOCABULARY = (
    "Cera",
    "Sera",
    "Sarah",
    "Chrome",
    "Google Chrome",
    "Opera",
    "Opera GX",
    "Flipkart",
    "YouTube",
    "Gmail",
    "Google Maps",
    "WhatsApp",
    "GitHub",
    "VS Code",
    "Visual Studio Code",
    "Python",
    "Notepad",
    "Spotify",
    "Windows",
    "Task Manager",
    "File Explorer",
)

# Near-miss transcriptions that are safe to correct automatically. Keys are
# matched case-insensitively on word boundaries, longest first.
_ENTITY_ALIASES: dict[str, str] = {
    "google chrome": "Chrome",
    "chrome browser": "Chrome",
    "crome": "Chrome",
    "chrom": "Chrome",
    "crome browser": "Chrome",
    "krome": "Chrome",
    "opera browser": "Opera",
    "opra": "Opera",
    "opera g x": "Opera GX",
    "flip kart": "Flipkart",
    "flipcart": "Flipkart",
    "flipkart": "Flipkart",
    "you tube": "YouTube",
    "youtube": "YouTube",
    "g mail": "Gmail",
    "git hub": "GitHub",
    "vs code": "VS Code",
    "v s code": "VS Code",
    "vscode": "VS Code",
    "visual studio code": "VS Code",
    "pie thon": "Python",
    "pythan": "Python",
    "python": "Python",
    "note pad": "Notepad",
    "notepad": "Notepad",
    "spot if i": "Spotify",
    "spotify": "Spotify",
    "task manager": "Task Manager",
    "file explorer": "File Explorer",
}

_ALIAS_PATTERN = re.compile(
    "|".join(
        r"\b" + re.escape(alias) + r"\b"
        for alias in sorted(_ENTITY_ALIASES, key=len, reverse=True)
    ),
    re.IGNORECASE,
)

# Leading politeness / command wrappers that are not part of a search query.
# Stripped iteratively (so "can you please search for ..." reduces fully) but
# only from the front, and never past the last real word.
_QUERY_LEAD = re.compile(
    r"^(?:"
    r"(?:hey|hi|ok|okay|so|please|kindly|just)\s+"
    r"|(?:can|could|would)\s+you\s+"
    r"|you\s+"
    r"|go\s+ahead\s+and\s+"
    r"|(?:search|look\s+up|find|google)\s+(?:for\s+|me\s+)?"
    r"|for\s+"
    r"|me\s+"
    r")",
    re.IGNORECASE,
)
_QUERY_TAIL = re.compile(
    r"(?:\s+(?:please|for\s+me|will\s+you|okay|ok|thanks|thank\s+you))?[.!?…]*$",
    re.IGNORECASE,
)
_GENERIC_QUERIES = {
    "it", "that", "this", "something", "anything", "stuff", "things",
    "search", "look", "find", "please", "okay", "ok", "you know",
}

# Scripts that are legitimate in English/Telugu conversation.
_ALLOWED_SCRIPTS = {"LATIN", "TELUGU"}
_SCRIPT_LABELS = {
    "CYRILLIC": "Russian/Cyrillic",
    "GREEK": "Greek",
    "ARABIC": "Arabic",
    "HEBREW": "Hebrew",
    "DEVANAGARI": "Hindi/Devanagari",
    "BENGALI": "Bengali",
    "TAMIL": "Tamil",
    "KANNADA": "Kannada",
    "MALAYALAM": "Malayalam",
    "GUJARATI": "Gujarati",
    "GURMUKHI": "Punjabi",
    "THAI": "Thai",
    "CJK": "Chinese/Japanese/Korean",
    "HANGUL": "Korean",
    "HIRAGANA": "Japanese",
    "KATAKANA": "Japanese",
    "ARMENIAN": "Armenian",
    "GEORGIAN": "Georgian",
}


def vocabulary(extra: str = "") -> list[str]:
    """Core vocabulary plus optional user terms (comma/newline separated)."""
    items: list[str] = list(CORE_VOCABULARY)
    for raw in re.split(r"[,\n;]+", extra or ""):
        term = raw.strip()
        if term and term.lower() not in {item.lower() for item in items}:
            items.append(term)
    return items[:64]


def language_codes(hint: str = "") -> list[str]:
    """Languages to declare to the ASR, defaulting to English + Telugu."""
    from . import config as cfg

    codes = cfg.normalize_language_hint(hint)
    return codes or list(DEFAULT_LANGUAGE_CODES)


def normalize_entities(text: str) -> str:
    """Repair common near-miss transcriptions of Cera's domain terms."""
    value = str(text or "")
    if not value:
        return value
    return _ALIAS_PATTERN.sub(lambda match: _ENTITY_ALIASES[match.group(0).lower()], value)


def clean_search_query(text: str) -> str:
    """Strip command wrappers without touching the actual query words."""
    query = " ".join(str(text or "").split())
    if not query:
        return ""
    # Only strip wrapper layers from the front; stop before eating the query.
    for _ in range(8):
        stripped = _QUERY_LEAD.sub("", query, count=1)
        if stripped == query or not stripped.strip():
            break
        query = stripped
    query = _QUERY_TAIL.sub("", query).strip()
    return query.strip(" \t\n\"'“”")


def is_ambiguous_query(query: str) -> bool:
    """True for fragments that are too weak to search without clarification."""
    cleaned = clean_search_query(query)
    if not cleaned:
        return True
    words = [w for w in re.split(r"\s+", cleaned) if w]
    if not words:
        return True
    if len(words) == 1:
        token = re.sub(r"[^\w]", "", words[0], flags=re.UNICODE)
        if len(token) < 3:
            return True
        if token.lower() in _GENERIC_QUERIES:
            return True
    if all(w.lower().strip(".,!?") in _GENERIC_QUERIES for w in words):
        return True
    return False


def _first_strong_script(char: str) -> Optional[str]:
    if not char.isalpha():
        return None
    try:
        name = unicodedata.name(char)
    except ValueError:
        return None
    for script in _SCRIPT_LABELS:
        if script in name:
            return script
    if "CJK" in name or "IDEOGRAPH" in name:
        return "CJK"
    return "LATIN" if "LATIN" in name else None


def script_violations(text: str) -> list[str]:
    """Return human labels for scripts outside English/Telugu, if any.

    Used for diagnostics and regression tests: it proves that unrelated
    language output would be detected rather than silently accepted.
    """
    found: set[str] = set()
    for char in str(text or ""):
        script = _first_strong_script(char)
        if script and script not in _ALLOWED_SCRIPTS:
            found.add(_SCRIPT_LABELS.get(script, script.title()))
    return sorted(found)


def unexpected_language(text: str) -> str:
    """A short diagnostic string, or '' when the text is English/Telugu."""
    violations = script_violations(text)
    return ", ".join(violations)


def normalize_names(text: str, names: Iterable[str] = ()) -> str:
    """Normalize entities plus user-provided names (best effort, case-insensitive)."""
    result = normalize_entities(text)
    for name in names:
        clean = str(name or "").strip()
        if len(clean) < 3:
            continue
        result = re.sub(rf"\b{re.escape(clean.lower())}\b", clean, result, flags=re.IGNORECASE)
    return result


def identify_language(text: str) -> str:
    """Identify scripts in a transcript, without pretending to identify raw audio."""
    telugu=any(0x0C00<=ord(ch)<=0x0C7F and ch.isalpha() for ch in text)
    latin=any(ch.isalpha() and 'LATIN' in unicodedata.name(ch,'') for ch in text)
    if telugu and latin: return 'te-en'
    if telugu: return 'te'
    if latin: return 'en'
    return 'unknown'

def normalize_assistant_address(text: str) -> str:
    """Normalize only a leading assistant address, not arbitrary personal names."""
    return re.sub(r'^(\s*)(?:sera|sarah|cera)(?=\s*[,!:]|\s*$)',r'\1Sera',text,flags=re.IGNORECASE)

def conversation_intent(text: str) -> str:
    """Conservative routing hints, never direct computer-action authorization."""
    value=unicodedata.normalize('NFC',text).casefold().strip()
    if any(term in value for term in ('అది కాదు','అలా కాదు','not that','actually, no')): return 'correction'
    if any(term in value for term in ('బాలేను','బాగోలేను','not feeling good','not doing well')): return 'emotional_support'
    if re.search(r'\b(?:video|media|youtube)\b',value) and re.search(r'\b(?:forward|seek forward)\b',value) and not re.search(r'\b(?:not|don.t|never)\b',value): return 'media_seek_forward'
    if re.search(r'\bchrome\b',value) and re.search(r'\bopen\b',value) and not re.search(r'\b(?:not|don.t|never)\b',value): return 'open_chrome'
    return 'conversation'
