"""Configuration, API key handling and settings persistence.

The Gemini API key is resolved in this order and is never printed or logged:

1. ``GEMINI_API_KEY`` environment variable (recommended, already set up).
2. ``%LOCALAPPDATA%\\Cera\\.env`` — written by the Settings dialog.
3. ``<workspace>\\.env`` — optional local developer override.

Persistent state (settings, session resumption handle, local key file) lives
under ``%LOCALAPPDATA%\\Cera`` — never inside the repository.
"""

from __future__ import annotations

import json
import os
import re
import threading
from dataclasses import asdict, dataclass, fields
from pathlib import Path
from typing import Optional

PACKAGE_DIR = Path(__file__).resolve().parent
WORKSPACE_DIR = PACKAGE_DIR.parent

# Verified against google-genai 3.8.0 with the Gemini Live v1beta API.
MODEL_DEFAULT = "gemini-3.8-live"
API_VERSION = "v1beta"

# Secondary (non-Live) free-tier text/multimodal model used for screen
# analysis, planning and text fallback. Configurable; overridable via settings.
TEXT_MODEL_DEFAULT = "gemini-3.5-flash-lite"

# Gemini Live prebuilt voices, verified against the official docs (2026).
# Gender is documented server-side: Puck (the API default) is MALE — the
# Phase 1 default made Cera sound male. Only female-sounding voices are
# offered, and only they may ever be persisted.
VOICE_DEFAULT = "Sulafat"  # warm — calm, mature, feminine
FEMALE_VOICES = (
    "Sulafat",       # warm
    "Vindemiatrix",  # gentle
    "Gacrux",        # mature
    "Aoede",         # breezy
    "Kore",          # firm
    "Despina",       # smooth
    "Zephyr",        # bright
    "Achernar",      # soft
    "Autonoe",       # bright
    "Callirrhoe",    # easy-going
    "Erinome",       # clear
    "Laomedeia",     # upbeat
    "Leda",          # youthful
    "Pulcherrima",   # forward
)
ALL_VOICES = frozenset(
    {
        "Achernar", "Achird", "Algenib", "Algieba", "Alnilam", "Aoede",
        "Autonoe", "Callirrhoe", "Charon", "Despina", "Enceladus", "Erinome",
        "Fenrir", "Gacrux", "Iapetus", "Kore", "Laomedeia", "Leda", "Orus",
        "Puck", "Pulcherrima", "Rasalgethi", "Sadachbia", "Sadaltager",
        "Schedar", "Sulafat", "Umbriel", "Vindemiatrix", "Zephyr",
        "Zubenelgenubi",
    }
)
# The user-facing selection list: female voices only.
VOICE_OPTIONS = list(FEMALE_VOICES)

# Echo protection modes: full-duplex AEC, half-duplex mic gate (fallback),
# or off (headphones — no acoustic echo path).
ECHO_MODES = ("aec", "half_duplex", "off")

_locker = threading.Lock()


class ConfigError(RuntimeError):
    """Raised when required configuration (e.g. the API key) is missing."""


def state_dir() -> Path:
    """Persistent Cera state directory (created on demand)."""
    base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
    path = Path(base) / "Cera"
    path.mkdir(parents=True, exist_ok=True)
    return path


def _read_env_file(path: Path) -> dict[str, str]:
    """Parse a minimal .env file. Missing file -> {}."""
    values: dict[str, str] = {}
    if not path.exists():
        return values
    try:
        raw = path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return values
    for line in raw.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        values[key.strip()] = value.strip().strip('"').strip("'")
    return values


def _env_files() -> list[Path]:
    return [state_dir() / ".env", WORKSPACE_DIR / ".env"]


def load_api_key() -> str:
    """Return the Gemini API key, or raise ConfigError with setup guidance."""
    key = os.environ.get("GEMINI_API_KEY", "").strip()
    if key:
        return key
    for path in _env_files():
        key = _read_env_file(path).get("GEMINI_API_KEY", "").strip()
        if key:
            return key
    raise ConfigError(
        "GEMINI_API_KEY is not set.\n\n"
        "Set it once in Windows:  Settings > System > About > Advanced system "
        "settings > Environment Variables, add GEMINI_API_KEY, then restart "
        "the terminal — or paste the key in Cera's Settings dialog, which "
        "stores it securely in %LOCALAPPDATA%\\Cera\\.env."
    )


def save_api_key_local(key: str) -> None:
    """Persist the key to %LOCALAPPDATA%\\Cera\\.env (never into the repo)."""
    key = (key or "").strip()
    if not key:
        raise ConfigError("Refusing to store an empty API key.")
    path = state_dir() / ".env"
    values = _read_env_file(path)
    values["GEMINI_API_KEY"] = key
    with _locker:
        tmp = path.with_suffix(".env.tmp")
        tmp.write_text("".join(f"{k}={v}\n" for k, v in values.items()), encoding="utf-8")
        os.replace(tmp, path)


@dataclass
class Settings:
    """User-editable settings. Persisted to %LOCALAPPDATA%\\Cera\\settings.json."""

    user_name: str = "Nick"
    voice_name: str = VOICE_DEFAULT
    model: str = MODEL_DEFAULT
    language_hint: str = ""  # BCP-47 hint (e.g. "te", "en-IN"); "" = English + Telugu
    vocabulary: str = ""  # optional extra ASR vocabulary terms (comma separated)
    echo_mode: str = "aec"  # "aec" | "half_duplex" | "off" (headphones)
    half_duplex_tail_ms: float = 350.0  # mic gate tail after playback (fallback mode)
    mic_gain: float = 1.0
    duck_enabled: bool = True
    duck_gain: float = 0.3
    duck_threshold: float = 0.05  # mic RMS above which playback ducks
    auto_reconnect: bool = True
    input_device: str = ""
    output_device: str = ""
    setup_timeout_s: float = 20.0
    shutdown_timeout_s: float = 8.0
    # Phase 2 — persistent Full Auto computer control
    trusted_autopilot: bool = False
    autopilot_roots: str = ""
    autopilot_commands: str = ""
    full_auto: bool = True  # routine actions auto-allowed; sensitive still confirmed
    text_model: str = TEXT_MODEL_DEFAULT  # secondary reasoning / multimodal model
    approved_dirs: str = ""  # ';'-separated extra approved file roots (workspace always allowed)
    # Optional secondary OpenAI-compatible gateway (disabled until configured).
    gateway_url: str = ""
    gateway_key: str = ""
    gateway_model: str = ""

    def clamped(self) -> "Settings":
        """Return a copy with numeric fields clamped to safe ranges."""
        s = Settings(**asdict(self))
        s.voice_name = normalize_voice(s.voice_name)
        s.echo_mode = normalize_echo_mode(s.echo_mode)
        s.mic_gain = max(0.1, min(4.0, float(s.mic_gain)))
        s.duck_gain = max(0.0, min(1.0, float(s.duck_gain)))
        s.duck_threshold = max(0.0, min(1.0, float(s.duck_threshold)))
        s.half_duplex_tail_ms = max(0.0, min(2000.0, float(s.half_duplex_tail_ms)))
        s.setup_timeout_s = max(5.0, min(60.0, float(s.setup_timeout_s)))
        s.shutdown_timeout_s = max(2.0, min(30.0, float(s.shutdown_timeout_s)))
        s.text_model = (s.text_model or TEXT_MODEL_DEFAULT).strip() or TEXT_MODEL_DEFAULT
        s.gateway_url = (s.gateway_url or "").strip()
        s.gateway_model = (s.gateway_model or "").strip()
        return s


def _settings_path() -> Path:
    return state_dir() / "settings.json"


_LANG_TOKEN = re.compile(r"^[A-Za-z]{2,3}(-[A-Za-z0-9]{1,8})*$")


def normalize_voice(name: Optional[str]) -> str:
    """Keep only female-sounding voices. Male or unknown names migrate to
    Sulafat — e.g. persisted settings from Phase 1 (default "Puck", which is
    male server-side) must never survive a load."""
    name = (name or "").strip()
    return name if name in FEMALE_VOICES else VOICE_DEFAULT


def normalize_echo_mode(mode: Optional[str]) -> str:
    """Any persisted echo_mode outside the known set falls back to AEC."""
    mode = (mode or "").strip()
    return mode if mode in ECHO_MODES else "aec"


def normalize_language_hint(hint: str) -> list[str]:
    """Split a comma/space-separated language hint into valid BCP-47 tokens.

    Invalid tokens are dropped; an empty result means automatic detection.
    The Gemini Live API requires well-formed BCP-47 codes — garbage values
    (e.g. from older settings files) must never reach the server.
    """
    if not hint:
        return []
    tokens = re.split(r"[,\s]+", hint.strip())
    return [t for t in tokens if t and _LANG_TOKEN.match(t)]


def approved_roots(settings: Optional["Settings"] = None) -> list[str]:
    """File roots Cera may read/write. The workspace and Cera's scratch dir are
    always approved; users may add extra roots via settings.approved_dirs."""
    settings = settings or load_settings()
    import sys
    roots = [] if getattr(sys,'frozen',False) else [str(WORKSPACE_DIR)]
    try:
        roots.append(str(state_dir() / "scratch"))
    except OSError:
        pass
    for raw in re.split(r"[;\n]+", settings.approved_dirs or ""):
        item = raw.strip().strip('"')
        if item:
            roots.append(str(Path(item).expanduser()))
    # De-duplicate while preserving order.
    seen: set[str] = set()
    unique = []
    for root in roots:
        key = root.lower()
        if key not in seen:
            seen.add(key)
            unique.append(root)
    return unique


def load_settings() -> Settings:
    """Load settings from disk, falling back to defaults for unknown/missing fields."""
    path = _settings_path()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError("settings.json root must be an object")
        known = {f.name for f in fields(Settings)}
        filtered = {k: v for k, v in data.items() if k in known}
        return Settings(**filtered).clamped()
    except (OSError, ValueError, TypeError, json.JSONDecodeError):
        return Settings()


def save_settings(settings: Settings) -> None:
    """Atomically persist settings."""
    payload = json.dumps(asdict(settings.clamped()), indent=2, ensure_ascii=False)
    with _locker:
        path = _settings_path()
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(payload, encoding="utf-8")
        os.replace(tmp, path)
