"""Screen understanding for Cera Phase 2.

On-demand screenshot capture, active-window identification, UI Automation
accessibility extraction, and Gemini multimodal analysis of the captured
image. There is NO continuous screen streaming: a screenshot is taken only
when a task needs it.

Privacy: screenshots are saved under ``%LOCALAPPDATA%\\Cera\\screenshots``
(never the repository) and are only sent to Gemini when ``analyze_screen`` is
called explicitly. No password / auth-code / sensitive-document redaction can
be perfect, so this module keeps multimodal analysis opt-in per task.
"""

from __future__ import annotations

import logging
from datetime import datetime
from pathlib import Path
from typing import Optional

from . import config as cfg

log = logging.getLogger("cera_next.screen")


def screen_dir() -> Path:
    path = cfg.state_dir() / "screenshots"
    path.mkdir(parents=True, exist_ok=True)
    return path


def capture_active_window_screenshot() -> dict:
    """Capture the primary monitor; return metadata (never raises)."""
    try:
        import mss
        import mss.tools

        stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
        out_path = screen_dir() / f"cera_screen_{stamp}.png"
        with mss.mss() as sct:
            monitor = sct.monitors[1]
            shot = sct.grab(monitor)
            mss.tools.to_png(shot.rgb, shot.size, output=str(out_path))
    except Exception as exc:
        return {"ok": False, "error": f"Screen capture failed: {exc}"}
    return {
        "ok": True,
        "path": str(out_path),
        "width": shot.width,
        "height": shot.height,
        "captured_at": datetime.now().isoformat(timespec="seconds"),
    }


def _foreground_context() -> tuple[str, str, str]:
    """Return ``(title, process, uia_text)`` for the foreground window."""
    title, process = "", ""
    try:
        from tools.os_control import active_window

        title, process = active_window()
    except Exception:
        pass
    uia_text = ""
    try:
        from tools.ui_control import read_foreground_text

        outcome = read_foreground_text(max_chars=2000)
        if outcome.get("ok"):
            uia_text = str(outcome.get("text", ""))
    except Exception:
        pass
    return title, process, uia_text


def analyze_screen(question: str, *, model: Optional[str] = None) -> dict:
    """Capture the screen and ask Gemini (multimodal) about what is visible.

    Degrades gracefully: if multimodal analysis is unavailable, the screenshot
    path plus the UI Automation text are still returned so the caller can
    reason from the accessibility tree.
    """
    question = (question or "").strip()
    if not question:
        return {"ok": False, "error": "No question provided for screen analysis."}

    capture = capture_active_window_screenshot()
    if not capture.get("ok"):
        return capture
    title, process, uia_text = _foreground_context()

    try:
        key = cfg.load_api_key()
    except cfg.ConfigError as exc:
        return {**capture, "ok": False, "error": str(exc)}

    model_name = model or cfg.load_settings().text_model
    image_bytes = Path(capture["path"]).read_bytes()
    prompt = (
        f"Question about the visible screen: {question}\n\n"
        f"Foreground window: {title or '(unknown)'} ({process or 'unknown'})\n"
        "UI Automation text (may be partial):\n"
        f"{uia_text[:1500] or '(none)'}\n\n"
        "Describe concisely what is visible and answer the question. Identify "
        "buttons, fields, menus and dialogs by their accessible names where "
        "possible. Keep the answer under 150 words."
    )
    try:
        from google import genai
        from google.genai import types as gt

        client = genai.Client(api_key=key, http_options=gt.HttpOptions(api_version=cfg.API_VERSION))
        response = client.models.generate_content(
            model=model_name,
            contents=[
                gt.Part(text=prompt),
                gt.Part(inline_data=gt.Blob(data=image_bytes, mime_type="image/png")),
            ],
        )
        analysis = (response.text or "").strip()
    except Exception as exc:
        log.warning("multimodal analysis failed: %s", exc)
        return {
            **capture,
            "ok": True,
            "window": title,
            "process": process,
            "uia_text": uia_text[:2000],
            "analysis": "",
            "degraded": True,
            "note": f"Multimodal analysis unavailable ({type(exc).__name__}); accessibility text returned instead.",
        }

    return {
        **capture,
        "ok": True,
        "window": title,
        "process": process,
        "uia_text": uia_text[:2000],
        "analysis": analysis,
        "model": model_name,
    }
