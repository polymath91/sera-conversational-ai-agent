"""Browser Intelligence 2.0 - explicit, verified browser targeting.

Why this module exists
----------------------
Phase 2 called ``open_target(url)`` (``webbrowser.open``) whenever the CDP
port was closed. That opened the *default* browser regardless of what the
user asked for, and ``launch_app("chrome")`` started Chrome on the user's
normal profile, which can sit on the profile picker. The assistant then
reported success even though navigation happened elsewhere.

Design
------
- One explicit browser request -> that browser only. There is no silent
  fallback: an unavailable browser produces a failure result with a reason.
- A browser is identified by the process that actually owns the CDP port
  (``chrome.exe`` vs ``opera.exe``), not by hope.
- If a debugging-enabled instance already exists on localhost it is reused
  (best effort, user's own session). Otherwise Cera launches a dedicated,
  persistent automation profile under ``%LOCALAPPDATA%\\Cera\\browser`` so
  logins survive between runs and no profile picker appears.
- Remote debugging is bound to ``127.0.0.1`` only; no browser security
  protection is disabled (no ``--no-sandbox``, no ``--disable-web-security``).
- Navigation is verified against the real page URL (host + search query).
  A result is never marked successful before that verification passes.
- The active session (browser, port, profile, window, tab URL/title) is kept
  in one process-wide manager so follow-up commands stay in the same browser.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import socket
import subprocess
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Optional
from urllib.parse import parse_qs, quote_plus, unquote_plus, urlparse

from . import cancellation
from . import config as cfg

CHROME = "chrome"
OPERA = "opera"
EDGE = "edge"


@dataclass(frozen=True)
class BrowserSpec:
    key: str
    display: str
    exe_names: tuple[str, ...]
    windows_paths: tuple[str, ...]
    port: int


SPECS: dict[str, BrowserSpec] = {
    CHROME: BrowserSpec(
        key=CHROME,
        display="Google Chrome",
        exe_names=("chrome.exe",),
        windows_paths=(r"Google\Chrome\Application\chrome.exe",),
        port=9223,
    ),
    OPERA: BrowserSpec(
        key=OPERA,
        display="Opera",
        exe_names=("opera.exe", "opera_gx.exe"),
        windows_paths=(
            r"Programs\Opera\opera.exe",
            r"Programs\Opera GX\opera.exe",
            r"Opera\opera.exe",
            r"Opera GX\opera.exe",
        ),
        port=9222,  # legacy Phase 2 port, kept for existing helpers
    ),
    EDGE: BrowserSpec(
        key=EDGE,
        display="Microsoft Edge",
        exe_names=("msedge.exe",),
        windows_paths=(r"Microsoft\Edge\Application\msedge.exe",),
        port=9224,
    ),
}

# Browser flags Cera must never pass: they weaken the browser's security.
FORBIDDEN_FLAGS = (
    "--no-sandbox",
    "--disable-web-security",
    "--disable-site-isolation-trials",
    "--ignore-certificate-errors",
    "--allow-running-insecure-content",
    "--remote-allow-origins=*",
)

_DEFAULT_TIMEOUT_MS = 25000
_LAUNCH_WAIT_S = 25.0

_MANAGER_LOCK = threading.Lock()
_MANAGER: Optional["BrowserManager"] = None


# ---------------------------------------------------------------------------
# Name / site normalization (pure helpers, unit-tested)
# ---------------------------------------------------------------------------

_FILLER_WORDS = {
    "open", "launch", "start", "run", "go", "goto", "to", "the", "a", "an",
    "please", "me", "for", "in", "on", "up", "app", "application", "browser",
    "website", "site", "lo", "ni", "chey", "cheyyi",
}

_BROWSER_ALIASES = {
    CHROME: {
        "chrome", "googlechrome", "chrom", "crome", "krome", "croam",
        "chromeapp", "chromebrowser",
    },
    OPERA: {
        "opera", "operabrowser", "operagx", "opra", "operag", "oprah",
    },
    EDGE: {
        "edge", "microsoftedge", "msedge", "edg",
    },
}


def _compact(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", str(text or "").lower())


def normalize_browser(name: str) -> str:
    """Map a spoken/written browser name to ``chrome``/``opera``/``edge``.

    Returns ``""`` when the text is empty or not a browser Cera controls.
    """
    raw = str(name or "").strip().lower()
    if not raw:
        return ""
    tokens = [t for t in re.split(r"[^a-z0-9]+", raw) if t and t not in _FILLER_WORDS]
    if not tokens:
        return ""
    compact = "".join(tokens)
    for key, aliases in _BROWSER_ALIASES.items():
        if compact in aliases:
            return key
        if " ".join(tokens) in aliases:
            return key
    return ""


def resolve_browser_arg(value: str) -> tuple[str, str]:
    """Return ``(browser_key, error)`` for an explicitly requested browser.

    An empty value means "reuse the current session or pick a sane default".
    An unrecognised value is an error, never a silent substitution.
    """
    raw = str(value or "").strip()
    if not raw:
        return "", ""
    key = normalize_browser(raw)
    if key:
        return key, ""
    return "", (
        f"'{raw}' is not a browser Cera can control. Supported: Chrome, Opera, "
        "Microsoft Edge. Cera will not redirect the request to another browser."
    )


# site key -> (domain, search URL template)
SITES: dict[str, tuple[str, str]] = {
    "google": ("google.com", "https://www.google.com/search?q={q}"),
    "youtube": ("youtube.com", "https://www.youtube.com/results?search_query={q}"),
    "flipkart": ("flipkart.com", "https://www.flipkart.com/search?q={q}"),
    "amazon": ("amazon.in", "https://www.amazon.in/s?k={q}"),
    "amazon.com": ("amazon.com", "https://www.amazon.com/s?k={q}"),
    "github": ("github.com", "https://github.com/search?q={q}"),
    "stackoverflow": ("stackoverflow.com", "https://stackoverflow.com/search?q={q}"),
    "wikipedia": ("wikipedia.org", "https://en.wikipedia.org/w/index.php?search={q}"),
    "bing": ("bing.com", "https://www.bing.com/search?q={q}"),
    "duckduckgo": ("duckduckgo.com", "https://duckduckgo.com/?q={q}"),
    "reddit": ("reddit.com", "https://www.reddit.com/search/?q={q}"),
    "linkedin": ("linkedin.com", "https://www.linkedin.com/search/results/all/?keywords={q}"),
    "imdb": ("imdb.com", "https://www.imdb.com/find/?q={q}"),
    "netflix": ("netflix.com", "https://www.netflix.com/search?q={q}"),
    "spotify": ("spotify.com", "https://open.spotify.com/search/{q}"),
}

SITE_ALIASES = {
    "google": {"google", "googlecom", "google search"},
    "youtube": {"youtube", "youtubecom", "you tube"},
    "flipkart": {"flipkart", "flipkartcom", "flip cart"},
    "amazon": {"amazon", "amazonin", "amazon india"},
    "amazon.com": {"amazoncom", "amazon us"},
    "github": {"github", "githubcom"},
    "stackoverflow": {"stackoverflow", "stack overflow"},
    "wikipedia": {"wikipedia", "wiki"},
    "bing": {"bing"},
    "duckduckgo": {"duckduckgo", "duck duck go"},
    "reddit": {"reddit"},
    "linkedin": {"linkedin"},
    "imdb": {"imdb"},
    "netflix": {"netflix"},
    "spotify": {"spotify", "spotify web"},
}

DIRECT_SITES = {
    "google": "https://www.google.com/",
    "youtube": "https://www.youtube.com/",
    "flipkart": "https://www.flipkart.com/",
    "amazon": "https://www.amazon.in/",
    "amazon.com": "https://www.amazon.com/",
    "github": "https://github.com/",
    "gmail": "https://mail.google.com/",
    "maps": "https://www.google.com/maps",
    "drive": "https://drive.google.com/",
    "chatgpt": "https://chatgpt.com/",
    "whatsapp": "https://web.whatsapp.com/",
    "python": "https://www.python.org/",
    "vs code": "https://code.visualstudio.com/",
    "vscode": "https://code.visualstudio.com/",
    "visual studio code": "https://code.visualstudio.com/",
    "stackoverflow": "https://stackoverflow.com/",
    "wikipedia": "https://www.wikipedia.org/",
    "linkedin": "https://www.linkedin.com/",
    "instagram": "https://www.instagram.com/",
    "netflix": "https://www.netflix.com/",
    "spotify": "https://open.spotify.com/",
    "reddit": "https://www.reddit.com/",
    "imdb": "https://www.imdb.com/",
    "x": "https://x.com/",
    "twitter": "https://x.com/",
    "telegram": "https://web.telegram.org/",
    "canva": "https://www.canva.com/",
    "notion": "https://www.notion.so/",
    "figma": "https://www.figma.com/",
}

_CURRENT_SITE_WORDS = {"current", "here", "this site", "same site", "open site", "site"}


def normalize_site(value: str) -> str:
    """Map a site name/domain to a known site key ("" when unknown)."""
    raw = " ".join(str(value or "").strip().lower().split())
    if not raw:
        return ""
    if raw in _CURRENT_SITE_WORDS:
        return "current"
    compact = _compact(raw)
    for key, aliases in SITE_ALIASES.items():
        if compact == _compact(key) or raw in aliases or compact in {_compact(a) for a in aliases}:
            return key
    # Bare domains, e.g. "flipkart.com" or "www.amazon.in".
    host = _host(raw if "://" in raw else f"https://{raw}")
    if host:
        for key, (domain, _template) in SITES.items():
            if host == domain or host.endswith("." + domain):
                return key
    return ""


def site_from_url(url: str) -> str:
    """The known site key whose domain owns ``url`` ("" when unknown)."""
    host = _host(url)
    if not host:
        return ""
    for key, (domain, _template) in SITES.items():
        if host == domain or host.endswith("." + domain):
            return key
    return ""


def direct_url(text: str) -> str:
    """Resolve a known website name to its canonical URL ("" when unknown)."""
    raw = " ".join(str(text or "").strip().lower().split())
    if not raw:
        return ""
    if raw.startswith(("http://", "https://")):
        return raw
    if "." in raw and " " not in raw:
        return "https://" + raw.lstrip("/")
    tokens = [t for t in re.split(r"[^a-z0-9.]+", raw) if t and t not in _FILLER_WORDS]
    if not tokens:
        return ""
    candidate = " ".join(tokens)
    for name, url in DIRECT_SITES.items():
        if candidate == name or _compact(candidate) == _compact(name):
            return url
    site = normalize_site(candidate)
    if site and site != "current":
        return DIRECT_SITES.get(site) or f"https://{SITES[site][0]}/"
    return ""


def search_url(query: str, site: str = "") -> str:
    """Build an encoded search URL, defaulting to a normal Google web search."""
    query = str(query or "").strip()
    key = normalize_site(site)
    if key == "current":
        key = ""
    if key in SITES and SITES[key][1]:
        return SITES[key][1].format(q=quote_plus(query))
    return SITES["google"][1].format(q=quote_plus(query))


# ---------------------------------------------------------------------------
# URL verification helpers (pure, unit-tested)
# ---------------------------------------------------------------------------

def _host(url: str) -> str:
    try:
        parsed = urlparse(str(url or "").strip())
    except ValueError:
        return ""
    host = (parsed.hostname or "").lower().strip(".")
    return host


def _bare_host(host: str) -> str:
    return host[4:] if host.startswith("www.") else host


# Host families that serve the same site under different country domains.
_SITE_FAMILIES = (
    {
        "google.com", "google.co.in", "google.co.uk", "google.com.au",
        "google.de", "google.ca", "google.fr", "google.co.jp", "google.ae",
        "google.co.nz", "google.es", "google.it", "google.com.br",
    },
    {"youtube.com", "m.youtube.com", "youtu.be"},
    {"amazon.in", "amazon.com", "amazon.co.uk", "amazon.ae"},
    {"flipkart.com", "www.flipkart.com"},
    {"github.com"},
    {"wikipedia.org", "en.wikipedia.org", "m.wikipedia.org"},
)


def same_site(expected_host: str, actual_host: str) -> bool:
    left, right = _bare_host(expected_host.lower()), _bare_host(actual_host.lower())
    if not left or not right:
        return False
    if left == right or right.endswith("." + left) or left.endswith("." + right):
        return True
    return any(left in family and right in family for family in _SITE_FAMILIES)


def _norm_query(value: str) -> str:
    return " ".join(str(value or "").replace("+", " ").split()).casefold()


def url_query(url: str) -> str:
    """The first search-ish query parameter value found in ``url``."""
    try:
        params = parse_qs(urlparse(str(url or "")).query)
    except ValueError:
        return ""
    for key in ("q", "query", "search_query", "search", "keywords", "k", "p"):
        values = params.get(key) or []
        if values:
            return unquote_plus(values[0])
    return ""


def query_matches(url: str, query: str) -> bool:
    """True when ``url`` carries the requested search query."""
    expected = _norm_query(query)
    if not expected:
        return True
    actual = _norm_query(url_query(url))
    if actual == expected:
        return True
    # Some sites rewrite separators (dashes vs spaces) in the query.
    return _norm_query(re.sub(r"[-_]+", " ", actual)) == _norm_query(
        re.sub(r"[-_]+", " ", expected)
    )


def is_internal_page(url: str) -> bool:
    lowered = str(url or "").strip().lower()
    return not lowered or lowered.startswith(
        ("chrome://", "opera://", "edge://", "about:", "chrome-extension://")
    )


def verify_navigation(
    target_url: str,
    actual_url: str,
    *,
    expect_query: str = "",
    expect_site: str = "",
) -> tuple[bool, str]:
    """Verify that the real page URL matches the intended navigation."""
    if is_internal_page(actual_url):
        return False, "the page never left the browser's internal start page"
    target_host, actual_host = _host(target_url), _host(actual_url)
    if not actual_host:
        return False, "the page URL could not be read after navigation"
    if expect_site and expect_site not in ("", "current"):
        domain = SITES.get(expect_site, ("", ""))[0]
        if domain and not same_site(domain, actual_host):
            return False, f"expected a {domain} page, but the active page is {actual_host}"
    elif target_host and not same_site(target_host, actual_host):
        return False, f"expected {_bare_host(target_host)}, but the active page is {actual_host}"
    if expect_query and not query_matches(actual_url, expect_query):
        found = url_query(actual_url) or "(no query in the URL)"
        return False, f"the requested search '{expect_query}' was not found in the page URL ({found})"
    if actual_url.lower().startswith(("http://", "https://")):
        return True, ""
    return False, f"unexpected page scheme in {actual_url}"


# ---------------------------------------------------------------------------
# Process / port / profile helpers
# ---------------------------------------------------------------------------

def port_open(port: int, host: str = "127.0.0.1", timeout: float = 0.35) -> bool:
    try:
        with socket.create_connection((host, int(port)), timeout=max(0.05, float(timeout))):
            return True
    except OSError:
        return False


def port_owner(port: int) -> Optional[dict]:
    """Identify the process listening on ``port`` (pid, name, exe, bind address)."""
    try:
        import psutil
    except Exception:
        return None
    try:
        conns = psutil.net_connections(kind="tcp")
    except Exception:
        return None
    for conn in conns:
        try:
            if getattr(conn.laddr, "port", 0) != int(port):
                continue
            if conn.status != psutil.CONN_LISTEN:
                continue
            pid = int(conn.pid or 0)
            name, exe = "", ""
            created = 0.0
            if pid:
                try:
                    proc = psutil.Process(pid)
                    name = str(proc.name() or "").lower()
                    exe = str(proc.exe() or "").lower()
                    created = float(proc.create_time())
                except Exception:
                    pass
            return {
                "pid": pid,
                "created": created,
                "name": name,
                "exe": exe,
                "address": str(getattr(conn.laddr, "ip", "") or ""),
            }
        except Exception:
            continue
    return None


def identify_browser(owner: Optional[dict]) -> str:
    if not owner:
        return ""
    name = str(owner.get("name") or "").lower()
    exe = str(owner.get("exe") or "").replace("/", "\\").lower()
    for key, spec in SPECS.items():
        for exe_name in spec.exe_names:
            if name == exe_name or exe.endswith("\\" + exe_name):
                return key
    return ""


def _is_local_bind(owner: dict) -> bool:
    address = str(owner.get("address") or "")
    return address in ("127.0.0.1", "::1", "::ffff:127.0.0.1", "localhost")


def _browser_roots() -> list[Path]:
    roots: list[Path] = []
    for env in ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA"):
        value = os.environ.get(env)
        if value:
            roots.append(Path(value))
    local = os.environ.get("LOCALAPPDATA")
    if local:
        roots.append(Path(local) / "Programs")
    return roots


def find_browser_exe(key: str) -> str:
    """Locate a browser executable, or "" when it is not installed."""
    spec = SPECS.get(key)
    if spec is None:
        return ""
    for name in spec.exe_names:
        found = shutil.which(name)
        if found:
            return found
    for root in _browser_roots():
        for relative in spec.windows_paths:
            candidate = root / relative
            try:
                if candidate.is_file():
                    return str(candidate)
            except OSError:
                continue
    return ""


def profile_root() -> Path:
    """Directory holding Cera's persistent browser automation profiles."""
    override = os.environ.get("CERA_BROWSER_PROFILE_ROOT", "").strip()
    base = Path(override) if override else cfg.state_dir() / "browser"
    base.mkdir(parents=True, exist_ok=True)
    return base


def profile_dir(key: str) -> Path:
    path = profile_root() / f"{key}-profile"
    path.mkdir(parents=True, exist_ok=True)
    marker = path / "cera-profile.json"
    if not marker.exists():
        try:
            marker.write_text(
                json.dumps(
                    {
                        "browser": key,
                        "created_by": "Cera",
                        "authorized": True,
                        "note": (
                            "Dedicated persistent automation profile. Cera never "
                            "reads the user's personal browser profile."
                        ),
                    },
                    indent=2,
                ),
                encoding="utf-8",
            )
        except OSError:
            pass
    return path


def build_launch_args(exe: str, port: int, profile: str | Path) -> list[str]:
    """Launch arguments: localhost-only debugging plus a dedicated profile."""
    args = [
        str(exe),
        f"--remote-debugging-port={int(port)}",
        "--remote-debugging-address=127.0.0.1",
        f"--user-data-dir={str(profile)}",
        "--no-first-run",
        "--no-default-browser-check",
    ]
    lowered = " ".join(args).lower()
    for forbidden in FORBIDDEN_FLAGS:
        if forbidden.lower() in lowered:  # defensive: never allow a weakened launch
            raise ValueError(f"Refusing to launch with insecure flag {forbidden}")
    return args


def launch_args_are_safe(args: list[str]) -> bool:
    lowered = " ".join(args).lower()
    return not any(flag.lower() in lowered for flag in FORBIDDEN_FLAGS) and any(
        str(arg).lower() == "--remote-debugging-address=127.0.0.1" for arg in args
    )


def discover_port(key: str) -> int:
    """Port of an already running, debugging-enabled instance of ``key``."""
    ports = [SPECS[key].port] + sorted(
        {spec.port for spec in SPECS.values() if spec.port != SPECS[key].port}
    )
    for port in ports:
        owner = port_owner(port)
        if owner and identify_browser(owner) == key and _is_local_bind(owner):
            return int(port)
    return 0


def window_for_pid(pid: int, prefer: str = "") -> tuple[str, int]:
    """Best-effort top-level window title/hwnd for a process (Windows only).

    When ``prefer`` (usually the active tab title) is given, a window whose
    title contains it is ranked first, so Cera reports the window the page is
    actually in rather than an unrelated browser window.
    """
    if os.name != "nt" or not pid:
        return "", 0
    try:
        from tools.os_control import _load_win32

        win32gui, _ = _load_win32()
    except Exception:
        return "", 0
    try:
        import win32process

        get_pid = lambda hwnd: int(win32process.GetWindowThreadProcessId(hwnd)[1])  # noqa: E731
    except Exception:  # pragma: no cover - pywin32 always ships win32process
        import ctypes
        from ctypes import wintypes

        _user32 = ctypes.windll.user32
        _user32.GetWindowThreadProcessId.argtypes = [
            wintypes.HWND,
            ctypes.POINTER(wintypes.DWORD),
        ]

        def get_pid(hwnd):  # type: ignore[misc]
            out = wintypes.DWORD()
            _user32.GetWindowThreadProcessId(hwnd, ctypes.byref(out))
            return int(out.value)

    found: list[tuple[str, int]] = []

    def _callback(hwnd, _extra) -> bool:
        try:
            if not win32gui.IsWindowVisible(hwnd):
                return True
            if get_pid(hwnd) != int(pid):
                return True
            title = str(win32gui.GetWindowText(hwnd) or "").strip()
            if title:
                found.append((title, int(hwnd)))
        except Exception:
            pass
        return True

    try:
        win32gui.EnumWindows(_callback, None)
    except Exception:
        return "", 0
    if not found:
        return "", 0
    needle = str(prefer or "").strip().lower()
    if needle:
        for title, hwnd in found:
            if title.lower().startswith(needle) or needle in title.lower():
                return title, hwnd
    return found[0]


# ---------------------------------------------------------------------------
# Session state
# ---------------------------------------------------------------------------

@dataclass
class BrowserSession:
    key: str
    port: int
    profile: str
    pid: int = 0
    process_created: float = 0.0
    process_exe: str = ""
    launch_mode: str = "launched"  # "launched" | "attached"
    active_url: str = ""
    active_title: str = ""
    window_title: str = ""
    window_hwnd: int = 0
    last_verified: float = 0.0
    verified: bool = False
    opened_at: float = field(default_factory=time.time)

    @property
    def display(self) -> str:
        return SPECS[self.key].display


# ---------------------------------------------------------------------------
# Playwright runtime (real CDP, imported lazily)
# ---------------------------------------------------------------------------

class BrowserRuntime:
    """Per-operation Playwright connection to one browser's CDP endpoint.

    Connections are deliberately short-lived: the browser itself (and all
    logins/tabs) stays alive, only the automation socket is closed. That keeps
    thread-handling simple and never closes the user's browser.
    """

    def __init__(self, port: int, timeout_ms: int = _DEFAULT_TIMEOUT_MS) -> None:
        self.cdp_url = f"http://127.0.0.1:{int(port)}"
        self.timeout_ms = max(3000, int(timeout_ms))
        self._pw: Any = None
        self._browser: Any = None
        self._context: Any = None
        self._active_url = ""

    # -- lifecycle -----------------------------------------------------
    def connect(self, active_url: str = "") -> dict:
        self._active_url = str(active_url or "")
        if not port_open(int(self.cdp_url.rsplit(":", 1)[-1])):
            return {"ok": False, "error": f"Nothing is listening on {self.cdp_url}."}
        try:
            from playwright.sync_api import sync_playwright
        except Exception as exc:  # pragma: no cover - dependency is installed
            return {"ok": False, "error": f"Playwright is not available ({exc})."}
        try:
            self._pw = sync_playwright().start()
            self._browser = self._pw.chromium.connect_over_cdp(
                self.cdp_url, timeout=self.timeout_ms
            )
            contexts = list(self._browser.contexts)
            self._context = contexts[0] if contexts else self._browser.new_context()
            return {"ok": True, "pages": len(self._pages())}
        except Exception as exc:
            self.disconnect()
            return {
                "ok": False,
                "error": (
                    f"Could not attach to the browser at {self.cdp_url}: {exc}. "
                    "Close that browser window and let Cera relaunch it."
                ),
            }

    def disconnect(self) -> None:
        pw, self._pw = self._pw, None
        # Never close the browser or its context: they are the user's session.
        self._browser = None
        self._context = None
        if pw is not None:
            try:
                pw.stop()
            except Exception:
                pass

    # -- pages ---------------------------------------------------------
    def _pages(self) -> list:
        try:
            return [page for page in self._context.pages if not page.is_closed()]
        except Exception:
            return []

    @staticmethod
    def _url(page) -> str:
        try:
            return str(page.url or "")
        except Exception:
            return ""

    @staticmethod
    def _title(page) -> str:
        try:
            return str(page.title() or "")
        except Exception:
            return ""

    def _active_page(self):
        pages = self._pages()
        if not pages:
            return None
        if self._active_url:
            for page in pages:
                if self._url(page) == self._active_url:
                    return page
            for page in pages:
                if self._active_url in self._url(page):
                    return page
        real = [page for page in pages if not is_internal_page(self._url(page))]
        return real[-1] if real else pages[-1]

    def _pick_page(self, *, reuse_match: str = "", reuse_active: bool = False):
        pages = self._pages()
        if not pages:
            page = self._context.new_page()
            return page, False
        if reuse_match:
            needle = reuse_match.strip().lower()
            for page in reversed(pages):
                haystack = f"{self._url(page)} {self._title(page)}".lower()
                if needle and needle in haystack:
                    return page, True
        if reuse_active:
            page = self._active_page()
            if page is not None:
                return page, True
        # Reuse an empty/new-tab page instead of piling up tabs.
        for page in pages:
            if is_internal_page(self._url(page)):
                return page, False
        return self._context.new_page(), False

    @staticmethod
    def _settle(page, timeout_ms: int = 2500) -> None:
        try:
            page.wait_for_load_state("domcontentloaded", timeout=min(5000, timeout_ms))
        except Exception:
            pass
        deadline = time.monotonic() + max(0.5, timeout_ms / 1000.0)
        while time.monotonic() < deadline:
            if not is_internal_page(BrowserRuntime._url(page)):
                return
            try:
                page.wait_for_timeout(150)
            except Exception:
                return

    @staticmethod
    def _front(page) -> None:
        try:
            page.bring_to_front()
        except Exception:
            pass

    # -- operations ----------------------------------------------------
    def navigate(self, url: str, *, reuse_match: str = "", reuse_active: bool = False) -> dict:
        page, reused = self._pick_page(reuse_match=reuse_match, reuse_active=reuse_active)
        try:
            page.goto(str(url), wait_until="domcontentloaded", timeout=self.timeout_ms)
            self._settle(page, self.timeout_ms)
            self._front(page)
            return {
                "ok": True,
                "url": self._url(page),
                "title": self._title(page),
                "reused_tab": reused,
            }
        except Exception as exc:
            return {
                "ok": False,
                "error": f"Navigation failed: {exc}",
                "url": self._url(page) if page is not None else "",
                "title": self._title(page) if page is not None else "",
                "reused_tab": reused,
            }

    def list_tabs(self) -> dict:
        pages = self._pages()
        if not pages:
            return {"ok": False, "error": "The browser has no open tabs.", "tabs": [], "count": 0}
        active = self._active_page()
        tabs = [
            {
                "index": index,
                "title": self._title(page),
                "url": self._url(page),
                "active": page is active,
            }
            for index, page in enumerate(pages)
        ]
        return {
            "ok": True,
            "tabs": tabs,
            "count": len(tabs),
            "active": next((t["index"] for t in tabs if t["active"]), None),
        }

    def switch_tab(self, needle: str) -> dict:
        wanted = str(needle or "").strip().lower()
        if not wanted:
            return {"ok": False, "error": "Which tab should I switch to?"}
        best = None
        for page in self._pages():
            title, url = self._title(page).lower(), self._url(page).lower()
            if title == wanted:
                score = 0
            elif title.startswith(wanted):
                score = 1
            elif wanted in title:
                score = 2
            elif wanted in url:
                score = 3
            else:
                continue
            if best is None or score < best[0]:
                best = (score, page)
        if best is None:
            available = "; ".join(
                f"{self._title(page) or '(untitled)'}" for page in self._pages()
            )
            return {"ok": False, "error": f"No tab matches '{needle}'. Open tabs: {available or '(none)'}"}
        page = best[1]
        self._front(page)
        self._active_url = self._url(page)
        return {"ok": True, "title": self._title(page), "url": self._url(page)}

    def read_page(self, max_chars: int = 2500) -> dict:
        page = self._active_page()
        if page is None:
            return {"ok": False, "error": "There is no tab to read."}
        try:
            limit = max(100, min(int(max_chars), 20000))
        except (TypeError, ValueError):
            limit = 2500
        try:
            text = str(page.inner_text("body", timeout=self.timeout_ms) or "")
        except Exception as exc:
            return {"ok": False, "error": f"Could not read the page text: {exc}", "url": self._url(page)}
        text = re.sub(r"[ \t\f\v]+", " ", text)
        text = re.sub(r"\n{3,}", "\n\n", text).strip()
        total = len(text)
        truncated = total > limit
        if truncated:
            text = text[:limit].rstrip() + "\n...[truncated]"
        return {
            "ok": True,
            "title": self._title(page),
            "url": self._url(page),
            "text": text,
            "chars": len(text),
            "total_chars": total,
            "truncated": truncated,
        }

    def research_links(self, expected_url):
        from .research import candidate_links
        page = self._active_page()
        if page is None or self._url(page) != expected_url:
            return dict(ok=False, links=[])
        cancellation.raise_if_cancelled()
        links = page.locator('a:has(h3)').evaluate_all('nodes => nodes.slice(0, 100).map(a => a.href)')
        return dict(ok=True, links=candidate_links(links))

    def click_text(self, label: str) -> dict:
        wanted = str(label or "").strip()
        if not wanted:
            return {"ok": False, "error": "What text should I click?"}
        page = self._active_page()
        if page is None:
            return {"ok": False, "error": "There is no tab to click in."}
        strategies = (
            ("link", lambda: page.get_by_role("link", name=wanted)),
            ("button", lambda: page.get_by_role("button", name=wanted)),
            ("text", lambda: page.get_by_text(wanted, exact=False)),
        )
        for kind, factory in strategies:
            try:
                locator = factory()
                count = min(locator.count(), 20)
            except Exception:
                continue
            for index in range(count):
                item = locator.nth(index)
                try:
                    if not item.is_visible():
                        continue
                    item.scroll_into_view_if_needed(timeout=1500)
                    item.click(timeout=6000)
                except Exception:
                    continue
                try:
                    page.wait_for_timeout(600)
                except Exception:
                    pass
                self._active_url = self._url(page)
                return {
                    "ok": True,
                    "label": wanted,
                    "matched_by": kind,
                    "url": self._url(page),
                    "page_title": self._title(page),
                }
        return {
            "ok": False,
            "error": f"No visible link, button or text matching '{wanted}'.",
            "url": self._url(page),
        }

    def scroll(self, amount: int = 600) -> dict:
        page = self._active_page()
        if page is None:
            return {"ok": False, "error": "There is no tab to scroll."}
        try:
            page.mouse.wheel(0, int(amount))
            return {"ok": True, "scrolled": int(amount), "url": self._url(page)}
        except Exception as exc:
            return {"ok": False, "error": f"Scroll failed: {exc}"}

    def _history(self, direction: str) -> dict:
        page = self._active_page()
        if page is None:
            return {"ok": False, "error": "There is no tab to navigate."}
        try:
            if direction == "back":
                page.go_back(wait_until="domcontentloaded", timeout=self.timeout_ms)
            else:
                page.go_forward(wait_until="domcontentloaded", timeout=self.timeout_ms)
            self._settle(page, 6000)
            return {"ok": True, "url": self._url(page), "title": self._title(page)}
        except Exception as exc:
            return {"ok": False, "error": f"{direction.title()} navigation failed: {exc}"}

    def back(self) -> dict:
        return self._history("back")

    def media_control(self,action,value=None):
        from .media_control import control
        return control(self._active_page(),action,value)

    def seek_forward(self,seconds=5):
        from .media_seek import seek_forward
        return seek_forward(self._active_page(),seconds)

    def forward(self) -> dict:
        return self._history("forward")


# ---------------------------------------------------------------------------
# Manager
# ---------------------------------------------------------------------------

RuntimeFactory = Callable[[int], Any]


class BrowserManager:
    """One process-wide, thread-safe browser session tracker."""

    def __init__(self, runtime_factory: Optional[RuntimeFactory] = None) -> None:
        self._lock = threading.RLock()
        self._session: Optional[BrowserSession] = None
        self._sessions: dict[str,BrowserSession] = {}
        self._browser_locks = {key:threading.RLock() for key in SPECS}
        self._runtime_factory: RuntimeFactory = runtime_factory or BrowserRuntime

    # -- session -------------------------------------------------------
    @property
    def session(self) -> Optional[BrowserSession]:
        return self.session_for()

    def session_for(self,browser: str = '') -> Optional[BrowserSession]:
        with self._lock:
            if not browser: return self._session
            key,err=resolve_browser_arg(browser)
            if err: return None
            if self._session is not None and self._session.key==key: return self._session
            return self._sessions.get(key)

    def session_for(self,browser: str = '') -> Optional[BrowserSession]:
        with self._lock:
            if not browser: return self._session
            key,err=resolve_browser_arg(browser)
            if err: return None
            if self._session is not None and self._session.key==key: return self._session
            return self._sessions.get(key)

    def reset(self) -> None:
        with self._lock:
            self._session=None
            self._sessions.clear()

    def status(self) -> dict:
        """Read-only snapshot of the active session (never launches a browser)."""
        with self._lock:
            session = self._session
        if session is None:
            return {
                "ok": False,
                "verified": False,
                "error": "No browser session is active yet.",
            }
        alive = self._alive(session)
        return {
            **self._describe(session),
            "ok": True,
            "running": alive,
            "verified": bool(session.verified and alive),
        }

    # -- lifecycle -----------------------------------------------------
    def ensure(self,browser: str = '') -> tuple[Optional[BrowserSession],Optional[dict]]:
        requested,err=resolve_browser_arg(browser)
        if err: return None,dict(ok=False,error=err,requested_browser=str(browser),fallback=False)
        with self._lock:
            if self._session is not None: self._sessions[self._session.key]=self._session
            current=self._session
        if requested: order=[requested]
        else: order=list(dict.fromkeys(([current.key] if current is not None else [])+list(self._auto_order())))
        for key in order:
            with self._browser_locks[key]:
                if cancellation.cancelled(): return None,dict(ok=False,cancelled=True,error='Browser request cancelled',fallback=False)
                with self._lock: session=self._sessions.get(key)
                if session is None or not self._alive(session):
                    launched=self._launch(key)
                    if not launched.get('ok'):
                        if requested: return None,launched
                        continue
                    session=launched['session']
                    if session.key!=key: return None,dict(ok=False,error='Browser identity mismatch',fallback=False)
                with self._lock:
                    self._sessions[key]=session
                    self._session=session
                return session,None
        return None,dict(ok=False,error='No controllable browser is available',fallback=False)

    def _auto_order(self) -> list[str]:
        installed = [key for key in (CHROME, OPERA, EDGE) if find_browser_exe(key)]
        return installed or [CHROME, OPERA, EDGE]

    def _alive(self,session: BrowserSession) -> bool:
        if not port_open(session.port): return False
        owner=port_owner(session.port)
        if not owner or identify_browser(owner)!=session.key or not _is_local_bind(owner): return False
        pid=int(owner.get('pid') or 0)
        if session.pid and pid!=session.pid: return False
        if session.process_created and float(owner.get('created') or 0)!=session.process_created: return False
        if session.process_exe and str(owner.get('exe') or '').casefold()!=session.process_exe.casefold(): return False
        return True

    def _launch(self, key: str) -> dict:
        spec = SPECS.get(key)
        if spec is None:
            return {"ok": False, "error": f"Unsupported browser '{key}'.", "fallback": False}
        exe = find_browser_exe(key)
        if not exe:
            return {
                "ok": False,
                "browser": key,
                "browser_display": spec.display,
                "error": (
                    f"{spec.display} is not installed, so Cera cannot perform this "
                    "in it. Cera will not open a different browser instead."
                ),
                "fallback": False,
            }
        existing = discover_port(key)
        if existing:
            owner = port_owner(existing) or {}
            session = BrowserSession(
                key=key,
                port=existing,
                profile="existing session",
                pid=int(owner.get("pid") or 0),
                process_created=float(owner.get("created") or 0),
                process_exe=str(owner.get("exe") or ""),
                launch_mode="attached",
            )
            self._refresh_window(session)
            return {"ok": True, "session": session, "attached": True}
        port = spec.port
        if port_open(port):
            owner = port_owner(port) or {}
            other = identify_browser(owner) or "another application"
            return {
                "ok": False,
                "browser": key,
                "browser_display": spec.display,
                "error": (
                    f"Port {port} (Cera's {spec.display} automation port) is already "
                    f"used by {other}. Close it and try again — Cera will not "
                    "control the wrong browser silently."
                ),
                "fallback": False,
            }
        try:
            profile = profile_dir(key)
            args = build_launch_args(exe, port, profile)
        except Exception as exc:
            return {"ok": False, "browser": key, "error": str(exc), "fallback": False}
        try:
            subprocess.Popen(
                args,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                stdin=subprocess.DEVNULL,
                close_fds=True,
            )
        except Exception as exc:
            return {
                "ok": False,
                "browser": key,
                "browser_display": spec.display,
                "error": f"Could not start {spec.display}: {exc}",
                "fallback": False,
            }
        deadline = time.monotonic() + _LAUNCH_WAIT_S
        owner: Optional[dict] = None
        while time.monotonic() < deadline:
            if cancellation.cancelled():
                return {"ok": False, "browser": key, "cancelled": True, "error": "Cancelled while starting the browser."}
            if port_open(port, timeout=0.25):
                owner = port_owner(port)
                if owner and identify_browser(owner) == key and _is_local_bind(owner):
                    break
            time.sleep(0.25)
        else:
            return {
                "ok": False,
                "browser": key,
                "browser_display": spec.display,
                "error": (
                    f"{spec.display} started but did not expose a verified localhost "
                    "debugging endpoint. Close Cera's browser window and try again."
                ),
                "fallback": False,
            }
        session = BrowserSession(
            key=key,
            port=port,
            profile=str(profile),
            pid=int((owner or {}).get("pid") or 0),
            process_created=float((owner or {}).get("created") or 0),
            process_exe=str((owner or {}).get("exe") or ""),
        )
        self._refresh_window(session)
        return {"ok": True, "session": session, "launched": True}

    @staticmethod
    def _refresh_window(session: BrowserSession) -> None:
        title, hwnd = window_for_pid(session.pid, prefer=session.active_title)
        if title:
            session.window_title = title
            session.window_hwnd = hwnd

    def _describe(self, session: BrowserSession) -> dict:
        return {
            "browser": session.key,
            "browser_display": session.display,
            "port": session.port,
            "profile": session.profile,
            "pid": session.pid,
            "launch_mode": session.launch_mode,
            "url": session.active_url,
            "title": session.active_title,
            "active_tab": session.active_url,
            "window": session.window_title,
            "window_hwnd": session.window_hwnd,
            "verified": bool(session.verified),
        }

    # -- operation plumbing -------------------------------------------
    def _cancelled_result(self, session: Optional[BrowserSession] = None) -> dict:
        payload = {
            "ok": False,
            "cancelled": True,
            "verified": False,
            "error": "Cancelled before the browser action completed.",
        }
        if session is not None:
            payload.update({"browser": session.key, "browser_display": session.display})
        return payload

    def _with_runtime(self, session: BrowserSession, operation: Callable[[Any], dict], *,
                      reuse_match: str = "", reuse_active: bool = False) -> dict:
        with self._browser_locks[session.key]:
            if not self._alive(session):
                return dict(ok=False,verified=False,browser=session.key,error='Browser endpoint identity changed; refusing input',fallback=False,attempted=False,failure_kind='endpoint_lost')
            if cancellation.cancelled():
                return self._cancelled_result(session)
            runtime = self._runtime_factory(session.port)
            try:
                connected = runtime.connect(session.active_url)
                if not connected.get('ok') and not cancellation.cancelled():
                    try:
                        runtime.disconnect()
                    except Exception:
                        pass
                    runtime = self._runtime_factory(session.port)
                    connected = runtime.connect(session.active_url)
                if not connected.get("ok"):
                    return {
                        **connected,
                        "attempted": False,
                        "failure_kind": "connect_failed",
                        "browser": session.key,
                        "browser_display": session.display,
                        "verified": False,
                        "fallback": False,
                    }
                if cancellation.cancelled():
                    return self._cancelled_result(session)
                if not self._alive(session):
                    return dict(ok=False,verified=False,browser=session.key,error='Browser process changed during connection; refusing input',fallback=False,attempted=False,failure_kind='endpoint_lost')
                result=operation(runtime)
                if not self._alive(session):
                    return dict(ok=False,verified=False,browser=session.key,error='Browser identity changed during operation; result cannot be verified',fallback=False)
                return result
            except cancellation.TaskCancelled:
                return self._cancelled_result(session)
            except Exception as exc:
                return {
                    "ok": False,
                    "error": f"{session.display} automation failed: {exc}",
                    "browser": session.key,
                    "browser_display": session.display,
                    "verified": False,
                    "fallback": False,
                }
            finally:
                try:
                    runtime.disconnect()
                except Exception:
                    pass

    # -- navigation ----------------------------------------------------
    def navigate(
        self,
        url: str,
        *,
        browser: str = "",
        reuse_match: str = "",
        reuse_active: bool = False,
        expect_query: str = "",
        expect_site: str = "",
    ) -> dict:
        session, err = self.ensure(browser)
        if err:
            return err
        assert session is not None
        target = str(url or "").strip()
        if not target:
            return {"ok": False, "error": "No URL to open.", "browser": session.key}
        verified, reason, data = False, "navigation was not attempted", {}
        for attempt in (1, 2):
            if cancellation.cancelled():
                return self._cancelled_result(session)
            data = self._with_runtime(
                session,
                lambda runtime: runtime.navigate(
                    target,
                    reuse_match=reuse_match,
                    reuse_active=reuse_active,
                ),
                reuse_match=reuse_match,
                reuse_active=reuse_active,
            )
            if not data.get("ok"):
                # One bounded retry only for transport-level failures.
                if attempt == 1:
                    time.sleep(0.5)
                    continue
                break
            verified, reason = verify_navigation(
                target,
                str(data.get("url") or ""),
                expect_query=expect_query,
                expect_site=expect_site,
            )
            if verified:
                break
            if attempt == 1:
                time.sleep(0.6)
        actual_url = str(data.get("url") or "")
        actual_title = str(data.get("title") or "")
        session.active_url = actual_url or session.active_url
        session.active_title = actual_title
        session.verified = bool(verified)
        session.last_verified = time.time() if verified else session.last_verified
        self._refresh_window(session)
        payload = {
            "ok": bool(verified),
            "verified": bool(verified),
            "browser": session.key,
            "browser_display": session.display,
            "port": session.port,
            "profile": session.profile,
            "url": actual_url or target,
            "title": actual_title,
            "requested_url": target,
            "query": expect_query,
            "site": expect_site,
            "reused_tab": bool(data.get("reused_tab")),
            "window": session.window_title,
            "window_hwnd": session.window_hwnd,
            "launch_mode": session.launch_mode,
            "fallback": False,
        }
        if not verified:
            payload["error"] = (
                f"Navigation to '{target}' was not verified: {reason}. "
                f"The active {session.display} page is '{actual_url or 'unknown'}'."
            )
        elif data.get("warning"):
            payload["warning"] = data["warning"]
        return payload

    # -- reading / interaction ----------------------------------------
    def tabs(self, browser: str = "") -> dict:
        session, err = self.ensure(browser)
        if err:
            return err
        assert session is not None
        data = self._with_runtime(session, lambda runtime: runtime.list_tabs())
        if not data.get("ok"):
            return {**data, "browser": session.key, "browser_display": session.display}
        return {
            **data,
            "browser": session.key,
            "browser_display": session.display,
            "verified": True,
        }

    def switch_tab(self, needle: str, browser: str = "") -> dict:
        session, err = self.ensure(browser)
        if err:
            return err
        assert session is not None
        data = self._with_runtime(session, lambda runtime: runtime.switch_tab(needle))
        if data.get("ok"):
            session.active_url = str(data.get("url") or session.active_url)
            session.active_title = str(data.get("title") or "")
            self._refresh_window(session)
        return {
            **data,
            "browser": session.key,
            "browser_display": session.display,
            "verified": bool(data.get("ok")),
        }

    def research_links(self, expected_url, browser=str()):
        session, err = self.ensure(browser)
        if err:
            return err
        if session is None or session.active_url != expected_url:
            return dict(ok=False, links=[])
        return self._with_runtime(session, lambda runtime: runtime.research_links(expected_url))

    def read_page(self, max_chars: int = 2500, browser: str = "") -> dict:
        session, err = self.ensure(browser)
        if err:
            return err
        assert session is not None
        data = self._with_runtime(session, lambda runtime: runtime.read_page(max_chars))
        if data.get("ok"):
            session.active_url = str(data.get("url") or session.active_url)
            session.active_title = str(data.get("title") or "")
        return {
            **data,
            "browser": session.key,
            "browser_display": session.display,
            "verified": bool(data.get("ok")),
        }

    def click_text(self, label: str, browser: str = "") -> dict:
        session, err = self.ensure(browser)
        if err:
            return err
        assert session is not None
        data = self._with_runtime(session, lambda runtime: runtime.click_text(label))
        if data.get("ok"):
            session.active_url = str(data.get("url") or session.active_url)
        return {
            **data,
            "browser": session.key,
            "browser_display": session.display,
            "verified": bool(data.get("ok")),
        }

    def scroll(self, amount: int = 600, browser: str = "") -> dict:
        session, err = self.ensure(browser)
        if err:
            return err
        assert session is not None
        data = self._with_runtime(session, lambda runtime: runtime.scroll(amount))
        return {**data, "browser": session.key, "browser_display": session.display}

    def _history(self, direction: str, browser: str = "") -> dict:
        session, err = self.ensure(browser)
        if err:
            return err
        assert session is not None
        data = self._with_runtime(session, lambda runtime: runtime.back() if direction == "back" else runtime.forward())
        if data.get("ok"):
            session.active_url = str(data.get("url") or session.active_url)
            session.active_title = str(data.get("title") or "")
        return {
            **data,
            "browser": session.key,
            "browser_display": session.display,
            "verified": bool(data.get("ok")),
        }

    def back(self, browser: str = "") -> dict:
        return self._history("back",browser=browser)

    def media_control(self,action,value=None,browser=''):
        session=self.session_for(browser)
        if session is None: return dict(ok=False,verified=False,error='No existing session for the requested browser',fallback=False)
        with self._browser_locks[session.key]:
            data=self._with_runtime(session,lambda runtime:runtime.media_control(action,value))
            state=data.get('state') or {}
            if data.get('ok') and data.get('verified') and state.get('url'):
                session.active_url=str(state['url'])
                session.last_verified=time.time()
                session.verified=True
            return {**data,'browser':session.key,'browser_display':session.display,'fallback':False}

    def seek_forward(self,seconds=5, browser: str = ""):
        session=self.session_for(browser)
        if session is None:
            return dict(ok=False,error='No existing verified browser session.')
        return self._with_runtime(session,lambda runtime: runtime.seek_forward(seconds))

    def forward(self, browser: str = "") -> dict:
        return self._history("forward",browser=browser)


def manager() -> BrowserManager:
    """The process-wide browser session manager."""
    global _MANAGER
    with _MANAGER_LOCK:
        if _MANAGER is None:
            _MANAGER = BrowserManager()
        return _MANAGER


def reset_manager() -> None:
    """Testing hook: forget the current session (does not close the browser)."""
    global _MANAGER
    with _MANAGER_LOCK:
        _MANAGER = None


def current_site() -> str:
    session = manager().session
    if session is None or not session.active_url:
        return ""
    return site_from_url(session.active_url)
