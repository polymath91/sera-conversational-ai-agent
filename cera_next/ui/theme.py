"""Cera Next dark theme: colors + QSS stylesheet."""

from __future__ import annotations

# Palette
BG = "#0B0E14"
BG_SOFT = "#11151F"
PANEL = "#161B28"
PANEL_ALT = "#1C2232"
BORDER = "#232A3C"
TEXT = "#E8EAF2"
TEXT_MUTED = "#8A90A6"
ACCENT = "#7C5CFF"  # speaking
TEAL = "#2BD9C7"  # listening
AMBER = "#FFB454"  # thinking
DANGER = "#FF5D6C"  # error / stop
OK = "#3ED598"  # connected

FONT_UI = "Segoe UI"

THEME = f"""
* {{
    font-family: "{FONT_UI}", sans-serif;
    color: {TEXT};
}}
QMainWindow, QWidget#root {{
    background: {BG};
}}
QFrame#header {{
    background: {BG_SOFT};
    border-bottom: 1px solid {BORDER};
}}
QLabel#appTitle {{
    font-size: 17px;
    font-weight: 600;
    letter-spacing: 1px;
}}
QLabel#statusLabel {{
    color: {TEXT_MUTED};
    font-size: 12px;
}}
QLabel#errorBanner {{
    background: rgba(255, 93, 108, 0.12);
    color: {DANGER};
    border: 1px solid rgba(255, 93, 108, 0.35);
    border-radius: 8px;
    padding: 8px 10px;
    font-size: 12px;
}}
QScrollArea#transcriptScroll {{
    background: transparent;
    border: none;
}}QScrollArea#transcriptScroll > QWidget > QWidget {{
    background: transparent;
}}
QScrollBar:vertical {{
    background: transparent;
    width: 8px;
    margin: 2px;
}}
QScrollBar::handle:vertical {{
    background: {BORDER};
    border-radius: 4px;
    min-height: 24px;
}}
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {{
    height: 0;
}}
QLabel[role="user"] {{
    background: {ACCENT};
    color: #FFFFFF;
    border-radius: 14px;
    padding: 8px 12px;
    font-size: 13px;
}}
QLabel[role="cera"] {{
    background: {PANEL};
    color: {TEXT};
    border: 1px solid {BORDER};
    border-radius: 14px;
    padding: 8px 12px;
    font-size: 13px;
}}
QLabel[role="interim"] {{
    background: transparent;
    color: {TEXT_MUTED};
    border: 1px dashed {BORDER};
    border-radius: 14px;
    padding: 8px 12px;
    font-size: 12px;
    font-style: italic;
}}
QLineEdit {{
    background: {PANEL};
    border: 1px solid {BORDER};
    border-radius: 12px;
    padding: 9px 12px;
    font-size: 13px;
    selection-background-color: {ACCENT};
}}
QLineEdit:focus {{
    border: 1px solid {ACCENT};
}}
QPushButton {{
    background: {PANEL_ALT};
    border: 1px solid {BORDER};
    border-radius: 12px;
    padding: 8px 14px;
    font-size: 13px;
    font-weight: 600;
}}
QPushButton:hover {{
    background: #252C40;
    border-color: #2E3852;
}}
QPushButton:pressed {{
    background: {PANEL};
}}
QPushButton#accent {{
    background: {ACCENT};
    color: #FFFFFF;
    border: none;
}}
QPushButton#accent:hover {{
    background: #8F74FF;
}}
QPushButton#accent:disabled {{
    background: {PANEL_ALT};
    color: {TEXT_MUTED};
}}
QPushButton#danger {{
    background: rgba(255, 93, 108, 0.15);
    color: {DANGER};
    border: 1px solid rgba(255, 93, 108, 0.5);
}}
QPushButton#danger:hover {{
    background: rgba(255, 93, 108, 0.28);
}}
QPushButton#icon {{
    background: transparent;
    border: 1px solid {BORDER};
    border-radius: 12px;
    padding: 7px;
    font-size: 15px;
}}
QPushButton#icon:checked {{
    background: {ACCENT};
    color: #FFFFFF;
    border-color: {ACCENT};
}}
QProgressBar#micMeter {{
    background: {PANEL};
    border: none;
    border-radius: 2px;
    max-height: 4px;
}}
QProgressBar#micMeter::chunk {{
    background: {TEAL};
    border-radius: 2px;
}}
QLabel#chip {{
    font-size: 11px;
    color: {TEXT_MUTED};
    border: 1px solid {BORDER};
    border-radius: 9px;
    padding: 2px 9px;
    background: {PANEL};
}}
QLabel#chip[state="on"] {{
    color: {OK};
    border-color: rgba(62, 213, 152, 0.55);
}}
QLabel#chip[state="off"] {{
    color: {DANGER};
    border-color: rgba(255, 93, 108, 0.55);
}}
QLabel#chip[state="warn"] {{
    color: {AMBER};
    border-color: rgba(255, 180, 84, 0.55);
}}
QFrame#dot {{
    border-radius: 5px;
    background: {TEXT_MUTED};
}}
QFrame#dot[state="connected"] {{
    background: {OK};
}}
QFrame#dot[state="busy"] {{
    background: {AMBER};
}}
QFrame#dot[state="error"] {{
    background: {DANGER};
}}
QFrame#activityPanel {{
    background: {PANEL};
    border: 1px solid {BORDER};
    border-radius: 12px;
}}
QLabel#activityTitle {{
    color: {TEXT_MUTED};
    font-size: 10px;
    font-weight: 700;
    letter-spacing: 1px;
}}
QLabel#activityProvider {{
    color: {TEAL};
    font-size: 10px;
}}
QLabel#activityTask {{
    color: {TEXT};
    font-size: 12px;
    font-weight: 600;
}}
QLabel#activityStep {{
    color: {TEXT_MUTED};
    font-size: 11px;
}}
QLabel#activityStep[status="ok"] {{
    color: {OK};
}}
QLabel#activityStep[status="error"],
QLabel#activityStep[status="unknown_tool"] {{
    color: {DANGER};
}}
QLabel#activityStep[status="cancelled"] {{
    color: {AMBER};
}}
QPushButton#activityCancel {{
    padding: 3px 10px;
    font-size: 11px;
    border-radius: 8px;
}}
QFrame#approvalBox {{
    background: rgba(255, 180, 84, 0.10);
    border: 1px solid rgba(255, 180, 84, 0.45);
    border-radius: 8px;
}}
QFrame#approvalBox QLabel {{
    color: {AMBER};
    font-size: 11px;
}}
QFrame#approvalBox QPushButton {{
    padding: 4px 10px;
    font-size: 11px;
    border-radius: 8px;
}}
QDialog {{
    background: {BG_SOFT};
}}
QDialog QLabel {{
    font-size: 12px;
}}
QComboBox {{
    background: {PANEL};
    border: 1px solid {BORDER};
    border-radius: 8px;
    padding: 6px 10px;
    font-size: 12px;
}}
QComboBox::drop-down {{
    border: none;
    width: 22px;
}}
QComboBox QAbstractItemView {{
    background: {PANEL_ALT};
    border: 1px solid {BORDER};
    selection-background-color: {ACCENT};
    outline: none;
}}
QCheckBox {{
    font-size: 12px;
    spacing: 8px;
}}
QCheckBox::indicator {{
    width: 16px;
    height: 16px;
    border-radius: 4px;
    border: 1px solid {BORDER};
    background: {PANEL};
}}
QCheckBox::indicator:checked {{
    background: {ACCENT};
    border-color: {ACCENT};
}}
QSlider::groove:horizontal {{
    height: 4px;
    background: {PANEL_ALT};
    border-radius: 2px;
}}
QSlider::handle:horizontal {{
    width: 14px;
    height: 14px;
    margin: -5px 0;
    border-radius: 7px;
    background: {ACCENT};
}}
QToolTip {{
    background: {PANEL_ALT};
    color: {TEXT};
    border: 1px solid {BORDER};
    padding: 4px 8px;
}}
"""

THEME += '''QLabel#voiceState { color: #A6B4CA; font-size: 13px; font-weight: 600; padding: 6px 14px; border: 1px solid #30394D; border-radius: 14px; background: #151B29; } QLabel#voiceState[state="listening"] { color: #42E4DF; } QLabel#voiceState[state="speaking"], QLabel#voiceState[state="thinking"] { color: #AC96FF; } QLabel#voiceState[state="executing"] { color: #F4C078; } QPushButton#navButton { font-size: 11px; padding: 7px 8px; border-radius: 8px; } QLabel#appTitle { font-size: 22px; font-weight: 700; color: #EAF5FF; }'''

# Sera 2.0 conversation workspace
THEME += '\nQWidget#root,QWidget#conversationMain {background:#17191e; color:#e9edf5;}\nQFrame#conversationSidebar {background:#111318; border-right:1px solid #2b303a;}\nQLabel#sidebarBrand {font-size:25pt; font-weight:600; color:#f2f4fa; padding:0 5px;}\nQLabel#eyebrow {font-size:8pt; color:#8992a3; padding:8px 5px 3px 5px;}\nQPushButton#newChatButton {background:#252a34; border:1px solid #39404e; border-radius:9px; text-align:left; padding:10px 12px; font-weight:600;}\nQPushButton#sidebarAction {background:transparent; border:none; text-align:left; padding:7px 10px; color:#c4cbd8;}\nQPushButton#sidebarAction:hover,QPushButton#quietButton:hover,QPushButton#messageAction:hover {background:#303541;}\nQListWidget#recentConversations {background:transparent; border:none; outline:0; color:#bac3d2;}\nQListWidget#recentConversations::item {padding:9px 6px; border-radius:6px;}\nQListWidget#recentConversations::item:selected {background:#303744; color:white;}\nQFrame#header {background:transparent; border:none; border-bottom:1px solid #2a3039; border-radius:0;}\nQLabel#appTitle {font-size:14pt; font-weight:600; color:#e9edf5;}\nQLabel#welcomeTitle {font-size:23pt; color:#e9edf5; font-weight:500; padding:26px 0 12px 0;}\nQTextBrowser#chatMessage {background:transparent; color:#e9edf5; border:none; border-radius:12px; selection-background-color:#4b638d;}\nQTextBrowser#chatMessage[role=user] {background:#282d37; border:1px solid #323947;}\nQLabel#messageAuthor {font-size:9pt; color:#a3b0c6; font-weight:600; padding-left:12px;}\nQPushButton#messageAction,QPushButton#quietButton {background:transparent; border:none; color:#a6b0c2; padding:5px 9px; font-size:9pt;}\nQFrame#composer {background:#22262f; border:1px solid #3a414e; border-radius:15px;}\nQFrame#composer QLineEdit {background:transparent; border:none; padding:10px 4px; color:#f0f2f8;}\nQFrame#inlineActivity,QFrame#activityPanel {background:#20242c; border:1px solid #333b49; border-radius:10px;}\nQLabel#activitySummary {font-size:9pt; color:#c3d1e5;}\nQPushButton#autopilotToggle {background:#272c36; border:1px solid #454e5e; border-radius:8px; padding:7px 10px;}\nQPushButton#autopilotToggle:checked {background:#24433c; border-color:#467f70; color:#b4efd9;}\nQLabel#voiceCaption {font-size:13pt; color:#d0d8e8; padding:8px;}\nQLabel#voiceState {font-size:18pt; font-weight:500; color:#e5e9f4;}\n'
