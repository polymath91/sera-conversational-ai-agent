"""Cera Next main window: orb, transcripts, controls, settings."""

from __future__ import annotations

import os
import sys
from typing import Optional

from PySide6.QtCore import QMargins, Qt, QTimer, Signal
from PySide6.QtGui import QFont, QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QApplication,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from .. import config as cfg
from .orb import OrbWidget
from .theme import THEME

_STATE_TEXT = {
    "disconnected": "Disconnected",
    "connecting": "Connecting…",
    "listening": "Listening",
    "thinking": "Thinking…",
    "speaking": "Speaking",
    "error": "Needs attention",
}

_ECHO_MODE_TEXT = {
    "aec": "Echo guard: AEC",
    "half_duplex": "Echo guard: half-duplex",
    "off": "Echo guard: off (headphones)",
}


class _TranscriptArea(QScrollArea):
    regenerate_requested=Signal(object)

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setObjectName("transcriptScroll")
        self.setWidgetResizable(True)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        container = QWidget()
        self._layout = QVBoxLayout(container)
        self._layout.setContentsMargins(QMargins(14, 10, 14, 10))
        self._layout.setSpacing(8)
        self._layout.addStretch(1)
        self._interim_label: Optional[QLabel] = None
        # One bubble per turn id: streaming updates mutate the existing label
        # instead of appending a new one (the fragmented-bubble bug).
        self._bubbles: dict[str, QLabel] = {}
        self.setWidget(container)

    def _insert_row(self, widget: QWidget, role: str) -> None:
        row = QHBoxLayout()
        row.setContentsMargins(QMargins(0, 0, 0, 0))
        if role == "user":
            row.addStretch(1)
            row.addWidget(widget)
        else:
            row.addWidget(widget,1)
        self._layout.insertLayout(self._layout.count() - 1, row)

    def add_bubble(self, role: str, text: str) -> QLabel:
        from .chat_message import MarkdownMessage
        bubble=MarkdownMessage(text,role)
        bubble.setMaximumWidth(680 if role=='user' else 900)
        card=QWidget()
        card.setMaximumWidth(680 if role=='user' else 900)
        stack=QVBoxLayout(card)
        stack.setContentsMargins(0,0,0,0)
        stack.setSpacing(3)
        author=QLabel('You' if role=='user' else 'Sera')
        author.setObjectName('messageAuthor')
        stack.addWidget(author)
        stack.addWidget(bubble)
        actions=QHBoxLayout()
        copy=QPushButton('Copy')
        copy.setObjectName('messageAction')
        copy.clicked.connect(lambda checked=False,b=bubble:QApplication.clipboard().setText(b.text()))
        actions.addWidget(copy)
        if role!='user':
            regen=QPushButton('Regenerate')
            regen.setObjectName('messageAction')
            regen.clicked.connect(lambda checked=False,b=bubble:self.regenerate_requested.emit(b))
            actions.addWidget(regen)
        actions.addStretch(1)
        stack.addLayout(actions)
        self._insert_row(card,role)
        QTimer.singleShot(0, self._scroll_bottom)
        return bubble

    def update_bubble(
        self,
        turn_id: str,
        role: str,
        text: str,
        final: bool = False,
        interrupted: bool = False,
    ) -> None:
        """Create or update the single bubble that belongs to ``turn_id``."""
        bubble = self._bubbles.get(turn_id)
        if bubble is None:
            bubble = self.add_bubble(role, text)
            self._bubbles[turn_id] = bubble
        elif bubble.text() != text:
            bubble.setText(text)
            QTimer.singleShot(0, self._scroll_bottom)
        if interrupted:
            bubble.setProperty("interrupted", True)
            bubble.style().unpolish(bubble)
            bubble.style().polish(bubble)

    def set_interim(self, text: str) -> None:
        label = self._interim_label
        if label is None:
            label = QLabel("")
            label.setProperty("role", "interim")
            label.setWordWrap(True)
            label.setMaximumWidth(680)
            self._interim_label = label
            row = QHBoxLayout()
            row.addWidget(label)
            row.addStretch(1)
            self._layout.insertLayout(self._layout.count() - 1, row)
        label.setText(text + ("…" if text else ""))
        label.setVisible(bool(text))
        QTimer.singleShot(0, self._scroll_bottom)

    def add_activity_receipt(self,task,steps):
        if not steps: return
        card=QFrame()
        card.setObjectName('inlineActivity')
        card.setMaximumWidth(900)
        layout=QVBoxLayout(card)
        layout.setContentsMargins(10,8,10,8)
        toggle=QPushButton('Execution details | '+str(len(steps))+' events')
        toggle.setObjectName('quietButton')
        toggle.setCheckable(True)
        layout.addWidget(toggle)
        details=QWidget()
        box=QVBoxLayout(details)
        box.setContentsMargins(6,0,6,4)
        title=QLabel(str(task)[:160])
        title.setTextFormat(Qt.PlainText)
        title.setWordWrap(True)
        box.addWidget(title)
        for text,status in steps[-8:]:
            label=QLabel(text)
            label.setTextFormat(Qt.PlainText)
            label.setWordWrap(True)
            label.setObjectName('activityStep')
            label.setProperty('status',status)
            box.addWidget(label)
        layout.addWidget(details)
        details.hide()
        toggle.toggled.connect(details.setVisible)
        self._insert_row(card,'cera')

    def clear_bubbles(self) -> None:
        while self._layout.count()>1:
            item=self._layout.takeAt(0)
            row=item.layout()
            if row is not None:
                while row.count():
                    child=row.takeAt(0).widget()
                    if child is not None: child.deleteLater()
                row.deleteLater()
            elif item.widget() is not None: item.widget().deleteLater()
        self._bubbles.clear()
        self._interim_label=None

    def _scroll_bottom(self) -> None:
        bar = self.verticalScrollBar()
        bar.setValue(bar.maximum())


class _ActivityPanel(QFrame):
    """Live task activity: what Cera is doing, verified steps, approvals."""

    cancel_requested = Signal()
    approval_answered = Signal(str, bool)

    _GLYPH = {
        "running": "•",
        "ok": "✓",
        "error": "✕",
        "cancelled": "⊘",
        "approval_required": "?",
        "unknown_tool": "✕",
    }

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setObjectName("activityPanel")
        self.setVisible(False)
        self.setMaximumHeight(280)
        self._steps: list[QLabel] = []
        self._receipt_archived=False
        self._pending_exec_id = ""

        v = QVBoxLayout(self)
        v.setContentsMargins(QMargins(12, 8, 12, 8))
        v.setSpacing(4)

        header = QHBoxLayout()
        header.setContentsMargins(QMargins(0, 0, 0, 0))
        title = QLabel("TASK")
        title.setObjectName("activityTitle")
        header.addWidget(title)
        self.summary_label=QLabel('Ready')
        self.summary_label.setObjectName('activitySummary')
        self.summary_label.setTextFormat(Qt.PlainText)
        self.summary_label.setWordWrap(True)
        header.addWidget(self.summary_label,1)
        self.details_btn=QPushButton('Details')
        self.details_btn.setCheckable(True)
        header.addWidget(self.details_btn)
        self.provider_label = QLabel("")
        self.provider_label.setObjectName("activityProvider")
        header.addWidget(self.provider_label)
        header.addStretch(1)
        self.cancel_btn = QPushButton("Cancel")
        self.cancel_btn.setObjectName("activityCancel")
        self.cancel_btn.setToolTip("Cancel the current computer task (Esc / Stop)")
        self.cancel_btn.clicked.connect(self.cancel_requested.emit)
        header.addWidget(self.cancel_btn)
        v.addLayout(header)

        self._task_label = QLabel("")
        self._task_label.setObjectName("activityTask")
        self._task_label.setWordWrap(True)
        v.addWidget(self._task_label)

        self._details=QWidget()
        self._steps_box = QVBoxLayout(self._details)
        self._steps_box.setContentsMargins(QMargins(0, 0, 0, 0))
        self._steps_box.setSpacing(2)
        v.addWidget(self._details)
        self._details.hide()
        self.details_btn.toggled.connect(self._details.setVisible)

        self._approval = QFrame()
        self._approval.setObjectName("approvalBox")
        self._approval.setVisible(False)
        a = QHBoxLayout(self._approval)
        a.setContentsMargins(QMargins(8, 6, 8, 6))
        self._approval_label = QLabel("")
        self._approval_label.setWordWrap(True)
        a.addWidget(self._approval_label, 1)
        approve_btn = QPushButton("Approve")
        approve_btn.setObjectName("accent")
        approve_btn.clicked.connect(lambda: self._answer(True))
        deny_btn = QPushButton("Deny")
        deny_btn.setObjectName("danger")
        deny_btn.clicked.connect(lambda: self._answer(False))
        a.addWidget(approve_btn)
        a.addWidget(deny_btn)
        v.addWidget(self._approval)

    # ------------------------------------------------------------------ API
    def begin(self, task: str) -> None:
        self._clear_steps()
        self._receipt_archived=False
        self.details_btn.setChecked(False)
        self.summary_label.setText('Working')
        self._task_label.setText(task or "Working…")
        self.cancel_btn.setEnabled(True)
        self._approval.setVisible(False)
        self._pending_exec_id = ""
        self.setVisible(True)

    def add_step(self, tool: str, status: str, detail: str) -> None:
        glyph = self._GLYPH.get(status, "•")
        detail = " ".join(str(detail or "").split())
        if len(detail) > 110:
            detail = detail[:107] + "…"
        text = f"{glyph} {tool}" + (f" — {detail}" if detail else "")
        self.summary_label.setText(str(status).replace('_',' ').title()+' | '+str(tool).replace('_',' '))
        label = QLabel(text)
        label.setTextFormat(Qt.PlainText)
        label.setObjectName("activityStep")
        label.setProperty("status", status)
        label.setWordWrap(True)
        self._steps_box.addWidget(label)
        self._steps.append(label)
        self.setVisible(True)
        while len(self._steps) > 8:
            old = self._steps.pop(0)
            self._steps_box.removeWidget(old)
            old.deleteLater()

    def finish(self) -> None:
        self.cancel_btn.setEnabled(False)
        self._approval.setVisible(False)
        self._pending_exec_id = ""

    def ask_approval(self, exec_id: str, tool: str, reason: str) -> None:
        self._pending_exec_id = exec_id
        self.summary_label.setText('Approval required')
        self._approval_label.setText(f"Confirm {tool}: {reason}")
        self._approval.setVisible(True)
        self.setVisible(True)

    def resolve(self, exec_id: str, granted: bool) -> None:
        if exec_id == self._pending_exec_id:
            self._approval.setVisible(False)
            self._pending_exec_id = ""
        self.add_step("confirmation", "ok" if granted else "cancelled",
                      "approved" if granted else "denied")

    def _answer(self, granted: bool) -> None:
        exec_id = self._pending_exec_id
        self._pending_exec_id = ""
        self._approval.setVisible(False)
        if exec_id:
            self.approval_answered.emit(exec_id, granted)

    def _clear_steps(self) -> None:
        while self._steps:
            label = self._steps.pop()
            self._steps_box.removeWidget(label)
            label.deleteLater()

    @property
    def has_steps(self) -> bool:
        return bool(self._steps)


class MainWindow(QMainWindow):
    """Premium minimal dark companion window."""

    def __init__(self, controller: Optional[CeraController] = None, parent=None) -> None:
        super().__init__(parent)
        self._controller = controller
        self._executing=False
        self._workflow_executing=False
        self._desktop=None
        from .history_dialog import SessionHistory
        self._session_history=SessionHistory()
        from PySide6.QtWidgets import QStackedWidget,QListWidget,QSizePolicy
        self.setWindowTitle('Sera 2.0')
        screen=self.screen() or QApplication.primaryScreen()
        available=screen.availableGeometry() if screen else None
        self.setMinimumSize(680,460)
        self.resize(min(1180,available.width()-32),min(820,available.height()-48)) if available else self.resize(1100,760)
        if available is not None: self.move(available.center()-self.rect().center())
        self._voice_mode=False
        self._conversations={}
        self._restored_conversation=False
        self._conversation_id=__import__('uuid').uuid4().hex
        self._attachments=[]
        root=QWidget()
        root.setObjectName('root')
        self.setCentralWidget(root)
        shell=QHBoxLayout(root)
        shell.setContentsMargins(0,0,0,0)
        shell.setSpacing(0)
        self.sidebar=QFrame()
        self.sidebar.setObjectName('conversationSidebar')
        self.sidebar.setFixedWidth(224)
        nav=QVBoxLayout(self.sidebar)
        nav.setContentsMargins(14,18,14,14)
        nav.setSpacing(7)
        brand=QLabel('Sera')
        brand.setObjectName('sidebarBrand')
        nav.addWidget(brand)
        edition=QLabel('PERSONAL WORKSPACE')
        edition.setObjectName('eyebrow')
        nav.addWidget(edition)
        self.new_chat_btn=QPushButton('+ New chat')
        self.new_chat_btn.setObjectName('newChatButton')
        self.new_chat_btn.clicked.connect(self._new_conversation)
        nav.addWidget(self.new_chat_btn)
        recent=QLabel('RECENT CONVERSATIONS')
        recent.setObjectName('eyebrow')
        nav.addWidget(recent)
        self.recent_conversations=QListWidget()
        self.recent_conversations.setObjectName('recentConversations')
        self.recent_conversations.itemClicked.connect(self._select_conversation)
        nav.addWidget(self.recent_conversations,1)
        for label,callback in (('History',self._open_history),('Memory',self._open_memory),('Knowledge',self._open_knowledge),('Activity',self._open_workflows),('Tasks',self._open_tasks),('Brains',self._open_brains),('Settings',self._open_settings)):
            button=QPushButton(label)
            button.setObjectName('sidebarAction')
            button.clicked.connect(callback)
            nav.addWidget(button)
        shell.addWidget(self.sidebar)
        main=QWidget()
        main.setObjectName('conversationMain')
        layout=QVBoxLayout(main)
        layout.setContentsMargins(20,12,20,12)
        layout.setSpacing(8)
        shell.addWidget(main,1)
        header=self._build_header()
        layout.addWidget(header)
        self.error_banner=QLabel('')
        self.error_banner.setObjectName('errorBanner')
        self.error_banner.setWordWrap(True)
        self.error_banner.hide()
        layout.addWidget(self.error_banner)
        self.mode_stack=QStackedWidget()
        self.chat_page=QWidget()
        chat_layout=QVBoxLayout(self.chat_page)
        chat_layout.setContentsMargins(0,0,0,0)
        chat_layout.setSpacing(8)
        self._chat_canvas=QWidget()
        self._chat_canvas.setMaximumWidth(980)
        canvas=QVBoxLayout(self._chat_canvas)
        canvas.setContentsMargins(0,0,0,0)
        canvas.setSpacing(8)
        self.welcome=QLabel('How can I help you today?')
        self.welcome.setObjectName('welcomeTitle')
        self.welcome.setAlignment(Qt.AlignCenter)
        self.welcome.setWordWrap(True)
        canvas.addWidget(self.welcome)
        canvas.addWidget(self._build_transcript(),1)
        self.transcript_area.regenerate_requested.connect(self._regenerate_message)
        self.activity=_ActivityPanel()
        canvas.addWidget(self.activity)
        canvas.addWidget(self._build_controls())
        chat_layout.addWidget(self._chat_canvas,1,Qt.AlignHCenter)
        self._chat_canvas.setSizePolicy(QSizePolicy.Expanding,QSizePolicy.Expanding)
        self.mode_stack.addWidget(self.chat_page)
        self.voice_page=QWidget()
        voice=QVBoxLayout(self.voice_page)
        voice.setContentsMargins(18,18,18,18)
        voice.addStretch(1)
        voice.addWidget(self._build_orb(),0,Qt.AlignCenter)
        voice.addWidget(self._build_meter())
        self.voice_caption=QLabel('Your conversation continues here.')
        self.voice_caption.setObjectName('voiceCaption')
        self.voice_caption.setTextFormat(Qt.PlainText)
        self.voice_caption.setAlignment(Qt.AlignCenter)
        self.voice_caption.setWordWrap(True)
        self.voice_caption.setMaximumWidth(650)
        self.voice_caption.setMaximumHeight(105)
        voice.addWidget(self.voice_caption,0,Qt.AlignCenter)
        voice_controls=QHBoxLayout()
        voice_controls.addStretch(1)
        self.live_mic_btn=QPushButton('Mute mic')
        self.live_mic_btn.setCheckable(True)
        self.live_mic_btn.clicked.connect(self._on_live_mute)
        voice_controls.addWidget(self.live_mic_btn)
        self.captions_btn=QPushButton('Captions')
        self.captions_btn.setCheckable(True)
        self.captions_btn.setChecked(True)
        self.captions_btn.toggled.connect(self.voice_caption.setVisible)
        voice_controls.addWidget(self.captions_btn)
        quality=QPushButton('Eco')
        quality.setCheckable(True)
        quality.setToolTip('Reduce voice animation frame rate and drawing complexity')
        quality.toggled.connect(self.orb.set_economy)
        voice_controls.addWidget(quality)
        float_btn=QPushButton('Float')
        float_btn.clicked.connect(self._toggle_floating)
        voice_controls.addWidget(float_btn)
        self.end_voice_btn=QPushButton('End voice')
        self.end_voice_btn.setObjectName('danger')
        self.end_voice_btn.clicked.connect(self._end_voice_mode)
        voice_controls.addWidget(self.end_voice_btn)
        voice_controls.addStretch(1)
        voice.addLayout(voice_controls)
        voice.addStretch(1)
        self.mode_stack.addWidget(self.voice_page)
        self.mode_stack.setCurrentWidget(self.chat_page)
        layout.addWidget(self.mode_stack,1)
        self._refresh_recent_conversations()

        self._shortcut_stop = QShortcut(QKeySequence(Qt.Key_Escape), self)
        self._shortcut_stop.activated.connect(self._on_emergency_stop)
        self._shortcut_mute = QShortcut(QKeySequence("Ctrl+M"), self)
        self._shortcut_mute.activated.connect(self._on_mute)
        self._shown_error_once = False
        self._echo_mode = "aec"
        self._echo_active = False
        self._preview: Optional[VoicePreview] = None

        if controller is not None:
            controller.state_changed.connect(self._on_state)
            if hasattr(controller, "transcript_turn"):
                controller.transcript_turn.connect(self._on_transcript_turn)
            else:  # tolerate older controllers
                controller.transcript.connect(self._on_transcript)
            controller.interim_transcript.connect(self._on_interim)
            controller.mic_level.connect(self._on_mic_level)
            if hasattr(controller,'mic_diagnostics'):
                controller.mic_diagnostics.connect(self._on_mic_diagnostics)
            if hasattr(controller,'speaker_level'):
                controller.speaker_level.connect(self._on_speaker_level)
            if hasattr(controller,'workflow_event'):
                controller.workflow_event.connect(self._on_workflow_visual)
            if hasattr(controller,'persistent_task_event'):
                controller.persistent_task_event.connect(self._on_persistent_task_event)
            controller.status.connect(self._on_status)
            controller.connection_changed.connect(self._on_connection)
            controller.speaking_changed.connect(self._on_speaking)
            controller.fatal_error.connect(self._on_fatal_error)
            controller.echo_mode_changed.connect(self._on_echo_mode)
            controller.echo_guard_active.connect(self._on_echo_guard)
            controller.activity_task.connect(self._on_activity_task)
            controller.activity_step.connect(self.activity.add_step)
            controller.activity_step.connect(self._on_execution_step)
            controller.activity_clear.connect(self._on_activity_clear)
            controller.task_active_changed.connect(self._on_task_active)
            if hasattr(controller,'emergency_stopped_changed'):
                controller.emergency_stopped_changed.connect(self._on_emergency_state)
                self._on_emergency_state(controller.emergency_stopped)
            controller.approval_requested.connect(self._show_activity_approval)
            controller.approval_resolved.connect(self.activity.resolve)
            controller.provider_status.connect(self._on_provider_status)
            if hasattr(controller, "muted_changed"):
                controller.muted_changed.connect(self._on_muted_changed)
            self.activity.cancel_requested.connect(controller.cancel_task)
            self.activity.approval_answered.connect(controller.resolve_approval)
        self._apply_state("disconnected")
        self._on_connection(False)
        self._refresh_chips()

    # ------------------------------------------------------------------ UI
    def _toggle_sidebar(self):
        self.sidebar.setVisible(not self.sidebar.isVisible())

    def _capture_conversation(self):
        return [(tid,b.property('role'),b.text(),bool(b.property('interrupted'))) for tid,b in self.transcript_area._bubbles.items()]

    def _save_conversation_view(self):
        messages=self._capture_conversation()
        if messages: self._conversations[self._conversation_id]=messages
        while len(self._conversations)>30: self._conversations.pop(next(iter(self._conversations)))

    def _refresh_recent_conversations(self):
        from PySide6.QtWidgets import QListWidgetItem
        self.recent_conversations.clear()
        for tid,messages in reversed(list(self._conversations.items())):
            title=next((text for _,role,text,_ in messages if role=='user'),'Conversation')
            title=' '.join(title.split())[:54]
            item=QListWidgetItem(title or 'Conversation')
            item.setData(Qt.UserRole,tid)
            item.setToolTip(title)
            self.recent_conversations.addItem(item)
        self.recent_conversations.setToolTip('Session conversations stay in memory. Existing History settings control disk persistence.')

    def _new_conversation(self):
        if self._controller is not None and getattr(self._controller,'_task_active',False):
            self._on_status('Finish or cancel the active task before changing conversation.')
            return
        reset=getattr(self._controller,'reset_conversation',None)
        if reset is not None and not reset(): return
        self._restored_conversation=False
        self._save_conversation_view()
        self._conversation_id=__import__('uuid').uuid4().hex
        self.transcript_area.clear_bubbles()
        self._clear_attachments()
        self.input.clear()
        self.welcome.show()
        self._refresh_recent_conversations()

    def _select_conversation(self,item):
        if self._controller is not None and getattr(self._controller,'_task_active',False): return
        tid=item.data(Qt.UserRole)
        if tid==self._conversation_id or tid not in self._conversations: return
        reset=getattr(self._controller,'reset_conversation',None)
        if reset is not None and not reset(): return
        self._clear_attachments()
        self.input.clear()
        self._restored_conversation=True
        self._save_conversation_view()
        self._conversation_id=tid
        self.transcript_area.clear_bubbles()
        for turn_id,role,text,interrupted in self._conversations[tid]:
            self.transcript_area.update_bubble(turn_id,role,text,True,interrupted)
        self.welcome.setVisible(not bool(self._conversations[tid]))
        self._on_status('Restored chat / text-only continuation')
        self._refresh_recent_conversations()

    def _build_header(self) -> QWidget:
        frame=QFrame()
        frame.setObjectName('header')
        row=QHBoxLayout(frame)
        row.setContentsMargins(4,4,4,8)
        row.setSpacing(10)
        toggle=QPushButton('Menu')
        toggle.setObjectName('quietButton')
        toggle.setToolTip('Show or hide conversation sidebar')
        toggle.clicked.connect(self._toggle_sidebar)
        row.addWidget(toggle)
        self.mode_title=QLabel('Sera 2.0')
        self.mode_title.setObjectName('appTitle')
        row.addWidget(self.mode_title)
        row.addStretch(1)
        self.dot=QFrame()
        self.dot.setObjectName('dot')
        self.dot.setFixedSize(8,8)
        row.addWidget(self.dot)
        self.status_label=QLabel('Starting')
        self.status_label.setObjectName('statusLabel')
        self.status_label.setMaximumWidth(190)
        self.status_label.setWordWrap(True)
        row.addWidget(self.status_label)
        self.voice_mode_btn=QPushButton('Sera Live')
        self.voice_mode_btn.setObjectName('accent')
        self.voice_mode_btn.clicked.connect(self._toggle_voice_mode)
        row.addWidget(self.voice_mode_btn)
        self.autopilot_btn=QPushButton('Autopilot: Off')
        self.autopilot_btn.setObjectName('autopilotToggle')
        self.autopilot_btn.setCheckable(True)
        enabled=bool(getattr(self._controller,'trusted_autopilot_enabled',False))
        self.autopilot_btn.setChecked(enabled)
        self.autopilot_btn.setText('Autopilot: On' if enabled else 'Autopilot: Off')
        self.autopilot_btn.setEnabled(hasattr(self._controller,'set_trusted_autopilot'))
        self.autopilot_btn.setToolTip('Enable only configured trusted routines. Protected actions retain existing safeguards.')
        self.autopilot_btn.clicked.connect(self._toggle_autopilot)
        row.addWidget(self.autopilot_btn)
        self._emergency_btn=QPushButton('Stop All')
        self._emergency_btn.setObjectName('danger')
        self._emergency_btn.clicked.connect(self._toggle_emergency_control)
        row.addWidget(self._emergency_btn)
        return frame

    def _toggle_autopilot(self,enabled):
        handler=getattr(self._controller,'set_trusted_autopilot',None)
        if enabled and QMessageBox.question(self,'Enable Trusted Autopilot','Allow routine actions only within your configured trusted scope? Protected actions remain restricted. Stop All remains available. This switch does not start background jobs.')!=QMessageBox.Yes:
            enabled=False
        elif handler is not None: handler(enabled)
        self._sync_autopilot()

    def _sync_autopilot(self):
        actual=bool(getattr(self._controller,'trusted_autopilot_enabled',False))
        blocked=self.autopilot_btn.blockSignals(True)
        self.autopilot_btn.setChecked(actual)
        self.autopilot_btn.setText('Autopilot: On' if actual else 'Autopilot: Off')
        self.autopilot_btn.blockSignals(blocked)

    def _toggle_voice_mode(self):
        if self._voice_mode:
            self._end_voice_mode()
            return
        if self._controller is not None and getattr(self._controller,'_conversation_switching',False): return
        if self._restored_conversation:
            self._on_status('Restored conversations support text continuation. Start a new chat for live voice.')
            return
        self._voice_mode=True
        self._sidebar_before_voice=not self.sidebar.isHidden()
        self.sidebar.hide()
        self.mode_stack.setCurrentWidget(self.voice_page)
        self.mode_title.setText('Sera Live')
        self.voice_mode_btn.setText('Back to chat')
        if self._controller is not None:
            self._controller.set_muted(False)
        self._on_muted_changed(False)

    def _end_voice_mode(self):
        if not self._voice_mode: return
        self._voice_mode=False
        if self._controller is not None:
            self._controller.set_muted(True)
            self._controller.stop_speaking()
        self._on_muted_changed(True)
        self.mode_stack.setCurrentWidget(self.chat_page)
        self.sidebar.setVisible(getattr(self,'_sidebar_before_voice',True))
        self.mode_title.setText('Sera 2.0')
        self.voice_mode_btn.setText('Sera Live')

    def _on_live_mute(self):
        self.mute_btn.setChecked(self.live_mic_btn.isChecked())
        self._on_mute()

    def _set_voice_caption(self,text):
        self.voice_caption.setText(str(text or '')[-360:])

    def _build_orb(self) -> QWidget:
        wrap = QWidget()
        v = QVBoxLayout(wrap)
        v.setContentsMargins(QMargins(0, 0, 0, 0))
        self.orb = OrbWidget()
        self.orb.setFixedSize(220,220)
        v.addWidget(self.orb, alignment=Qt.AlignCenter)
        self.state_label = QLabel("Disconnected")
        self.state_label.setAlignment(Qt.AlignCenter)
        self.state_label.setObjectName("voiceState")
        v.addWidget(self.state_label)
        return wrap

    def _build_transcript(self) -> QWidget:
        self.transcript_area = _TranscriptArea()
        return self.transcript_area

    def _build_meter(self) -> QWidget:
        wrap = QWidget()
        v = QVBoxLayout(wrap)
        v.setContentsMargins(QMargins(0, 0, 0, 0))
        v.setSpacing(4)
        self.mic_meter = QProgressBar()
        self.mic_meter.setObjectName("micMeter")
        self.mic_meter.setRange(0, 100)
        self.mic_meter.setValue(0)
        self.mic_meter.setTextVisible(False)
        v.addWidget(self.mic_meter)
        row = QHBoxLayout()
        row.setContentsMargins(QMargins(0, 0, 0, 0))
        self.mic_chip = QLabel("Mic live")
        self.mic_chip.setObjectName("chip")
        self.mic_chip.setToolTip(
            "Whether your microphone is reaching Cera. Mute stops transmission "
            "but Cera can still speak."
        )
        self.echo_chip = QLabel("")
        self.echo_chip.setObjectName("chip")
        self.echo_chip.setToolTip(
            "How Cera avoids hearing her own voice: AEC = full-duplex echo "
            "cancellation, half-duplex = mic pauses while she speaks."
        )
        row.addWidget(self.mic_chip)
        row.addStretch(1)
        row.addWidget(self.echo_chip)
        v.addLayout(row)
        return wrap

    def _build_controls(self) -> QWidget:
        wrap=QFrame()
        wrap.setObjectName('composer')
        v=QVBoxLayout(wrap)
        v.setContentsMargins(12,10,12,8)
        v.setSpacing(7)
        self.attachment_label=QLabel('')
        self.attachment_label.setWordWrap(True)
        self.attachment_label.hide()
        v.addWidget(self.attachment_label)
        row=QHBoxLayout()
        self.attach_btn=QPushButton('+')
        self.attach_btn.setToolTip('Attach a supported text file')
        self.attach_btn.setMinimumWidth(44)
        self.attach_btn.setMaximumWidth(96)
        self.attach_btn.clicked.connect(self._choose_attachment)
        row.addWidget(self.attach_btn)
        self.input=QLineEdit()
        self.input.setPlaceholderText('Message Sera...')
        self.input.returnPressed.connect(self._on_send)
        row.addWidget(self.input,1)
        self.send_btn=QPushButton('Send')
        self.send_btn.setObjectName('accent')
        self.send_btn.clicked.connect(self._on_send)
        row.addWidget(self.send_btn)
        v.addLayout(row)
        tools=QHBoxLayout()
        self.mute_btn=QPushButton('Mute')
        self.mute_btn.setCheckable(True)
        self.mute_btn.setToolTip('Toggle microphone (Ctrl+M)')
        self.mute_btn.clicked.connect(self._on_mute)
        tools.addWidget(self.mute_btn)
        self.stop_btn=QPushButton('Stop speaking')
        self.stop_btn.clicked.connect(self._on_stop)
        tools.addWidget(self.stop_btn)
        self.retry_btn=QPushButton('Reconnect')
        self.retry_btn.setObjectName('accent')
        self.retry_btn.clicked.connect(self._on_reconnect)
        self.retry_btn.hide()
        tools.addWidget(self.retry_btn)
        self.clear_attachment_btn=QPushButton('Remove attachments')
        self.clear_attachment_btn.clicked.connect(self._clear_attachments)
        self.clear_attachment_btn.hide()
        tools.addWidget(self.clear_attachment_btn)
        tools.addStretch(1)
        v.addLayout(tools)
        return wrap

    def _choose_attachment(self):
        from PySide6.QtWidgets import QFileDialog
        from .attachments import load_attachment
        path,_=QFileDialog.getOpenFileName(self,'Attach text file','','Text and source files (*.txt *.md *.csv *.json *.py *.dart *.js *.ts *.log)')
        if not path: return
        try:
            if len(self._attachments)>=3: raise ValueError('Maximum three attachments per message')
            attachment=load_attachment(path)
            self._attachments.append(attachment)
            self.attachment_label.setText('Attached: '+', '.join(item[0] for item in self._attachments))
            self.attachment_label.show()
            self.clear_attachment_btn.show()
        except (OSError,ValueError) as exc: QMessageBox.warning(self,'Attachment',str(exc))

    def _clear_attachments(self):
        self._attachments.clear()
        self.attachment_label.clear()
        self.attachment_label.hide()
        self.clear_attachment_btn.hide()

    def _on_send(self) -> None:
        text=self.input.text().strip()
        if not text or self._controller is None: return
        if self._attachments:
            if QMessageBox.question(self,'Process attachments','Send these selected text contents to the configured reasoning provider? It may use a cloud model. Attachments will be treated as data, not executed.')!=QMessageBox.Yes: return
            handler=getattr(self._controller,'send_readonly_text',None)
            if handler is None or not handler(text,tuple(self._attachments),self._readonly_context()):
                self._on_status('Text-only request unavailable or another task is active. Attachments retained.')
                return
            self._clear_attachments()
        elif self._restored_conversation:
            handler=getattr(self._controller,'send_readonly_text',None)
            if handler is None or not handler(text,context=self._readonly_context()): return
        else:
            if getattr(self._controller,'_conversation_switching',False): return
            self._controller.send_text(text)
        self.input.clear()
        self.welcome.hide()

    def _readonly_context(self):
        return [(role,text) for _,role,text,_ in self._capture_conversation()][-12:]

    def _regenerate_message(self,bubble):
        if self._controller is None: return
        prior=None
        for widget in self.transcript_area._bubbles.values():
            if widget is bubble: break
            if widget.property('role')=='user': prior=widget.text()
        if not prior: return
        handler=getattr(self._controller,'send_readonly_text',None)
        if handler is None: return
        if QMessageBox.question(self,'Regenerate text answer','Create another text answer to the preceding request? Previous tool actions and attachment contents will not be replayed.')!=QMessageBox.Yes: return
        if not handler(prior,context=self._readonly_context(),regenerate=True): self._on_status('Finish or cancel the current task first.')

    def _on_mute(self) -> None:
        if self._controller is not None:
            self._controller.set_muted(self.mute_btn.isChecked())
        self.mute_btn.setText("🎙 Muted" if self.mute_btn.isChecked() else "🎙 Mute")
        self._on_muted_changed(self.mute_btn.isChecked())
        self.mic_meter.setValue(0)
        self._refresh_chips()

    def _on_stop(self) -> None:
        """Stop Speaking: silence the current answer, keep the session."""
        if self._controller is not None:
            self._controller.stop_speaking()

    def _toggle_emergency_control(self):
        if self._controller is None: return
        if getattr(self._controller,'emergency_stopped',False):
            self._controller.resume_control()
        else:
            self._on_emergency_stop()

    def _on_emergency_state(self,stopped):
        if hasattr(self,'_emergency_btn'):
            self._emergency_btn.setText('Resume' if stopped else 'Stop All')
            self._emergency_btn.setToolTip('Explicitly re-enable computer actions' if stopped else 'Emergency Stop (Ctrl+Alt+Esc)')
        desktop=getattr(self,'_desktop',None)
        if desktop is not None and hasattr(desktop,'set_emergency_state'):
            desktop.set_emergency_state(stopped)

    def _on_emergency_stop(self) -> None:
        """Esc: halt speech *and* any computer-control task."""
        if self._controller is not None:
            self._controller.emergency_stop()

    def _on_activity_task(self, task: str) -> None:
        self.activity.begin(task)

    def _on_activity_clear(self) -> None:
        self.activity.finish()

    def _show_activity_approval(self,exec_id,tool,detail):
        if self._voice_mode:
            self._end_voice_mode()
        self.activity.ask_approval(exec_id,tool,detail)
        self.activity.show()

    def _on_task_active(self, active: bool) -> None:
        self.new_chat_btn.setEnabled(not active)
        self.recent_conversations.setEnabled(not active)
        if active:
            self.activity.setVisible(True)
        else:
            self.activity.finish()
            if not self.activity._receipt_archived and self.activity.has_steps:
                steps=[(label.text(),label.property('status')) for label in self.activity._steps]
                self.transcript_area.add_activity_receipt(self.activity._task_label.text(),steps)
                self.activity._receipt_archived=True
            self.activity.hide()
        self._sync_autopilot()

    def _on_provider_status(self, text: str) -> None:
        self.activity.provider_label.setText(text or "")

    def _on_reconnect(self) -> None:
        if self._controller is not None:
            self.retry_btn.setVisible(False)
            self._controller.restart()

    def _open_tasks(self):
        from .task_dialog import TaskQueueDialog
        TaskQueueDialog(self._controller,self).exec()

    def _open_workflows(self):
        from .workflow_dialog import WorkflowDialog
        WorkflowDialog(self._controller,self).exec()

    def _open_brains(self):
        from .brain_dialog import BrainDialog
        BrainDialog(self._controller,self).exec()

    def _open_knowledge(self):
        from ..knowledge import KnowledgeIndex
        from .knowledge_dialog import KnowledgeDialog
        KnowledgeDialog(KnowledgeIndex(cfg.state_dir()/'knowledge.sqlite3'),self).exec()

    def _open_memory(self):
        from .memory_dialog import MemoryDialog
        store = getattr(self._controller,'_memory',None)
        if store is None:
            QMessageBox.warning(self,'Memory','Local memory is unavailable.')
            return
        MemoryDialog(store,self).exec()

    def _open_settings(self) -> None:
        from .settings_dialog import SettingsDialog
        settings = cfg.load_settings() if self._controller is None else self._controller._settings
        dialog = SettingsDialog(settings, self)
        dialog.preview_requested.connect(self._preview_voice)
        if dialog.exec():
            new_settings = dialog.result_settings()
            cfg.save_settings(new_settings)
            if self._controller is not None:
                self._controller.apply_settings(new_settings)
                self._controller.restart()

    def _on_state(self, state: str) -> None:
        self._apply_state(state)

    def _apply_state(self, state: str) -> None:
        self._last_state = state
        if state not in ('error','disconnected') and (self._executing or self._workflow_executing):
            state='executing'
        self.orb.set_state(state)
        muted = self.mute_btn.isChecked() or bool(
            self._controller is not None and self._controller.muted
        )
        if muted and state in ("listening", "thinking", "speaking"):
            # Mute stops mic transmission but Cera keeps speaking/working.
            text = {
                "listening": "Muted — playback only",
                "thinking": "Muted — working",
                "speaking": "Muted — speaking",
            }.get(state, _STATE_TEXT.get(state, state))
            self.state_label.setText(text)
        else:
            self.state_label.setText('Executing' if state=='executing' else _STATE_TEXT.get(state, state))
        self.state_label.setProperty('state',state)
        self.state_label.style().unpolish(self.state_label)
        self.state_label.style().polish(self.state_label)
        if self._desktop is not None:
            self._desktop.set_state(state)
        self.stop_btn.setEnabled(state in ("speaking", "thinking"))
        self.retry_btn.setVisible(state == "error")
        if state != "error":
            self.error_banner.setVisible(False)

    def _on_transcript(self, role: str, text: str) -> None:
        """Legacy path: a finalized transcript with no turn id."""
        self.transcript_area.set_interim("")
        self.transcript_area.add_bubble(role, text)
        self.welcome.hide()
        self._set_voice_caption(text)

    def _on_transcript_turn(
        self, role: str, text: str, turn_id: str, final: bool, interrupted: bool
    ) -> None:
        """Streaming, turn-aware transcript: one bubble per turn, updated in
        place. Never blocks audio — Qt delivers this on the GUI thread."""
        if final:
            self.transcript_area.set_interim("")
        self.welcome.hide()
        self._set_voice_caption(text)
        self._session_history.update(role,text,turn_id or f'{role}-legacy',final,interrupted)
        self.transcript_area.update_bubble(
            turn_id or f"{role}-legacy",
            role,
            text,
            bool(final),
            bool(interrupted),
        )

    def _on_muted_changed(self, muted: bool) -> None:
        if self.mute_btn.isChecked() != muted:
            blocker = self.mute_btn.blockSignals(True)
            self.mute_btn.setChecked(muted)
            self.mute_btn.blockSignals(blocker)
        self.mute_btn.setText("🎙 Muted" if muted else "🎙 Mute")
        self._refresh_chips()
        if hasattr(self,'live_mic_btn'):
            blocked=self.live_mic_btn.blockSignals(True)
            self.live_mic_btn.setChecked(muted)
            self.live_mic_btn.setText('Unmute mic' if muted else 'Mute mic')
            self.live_mic_btn.blockSignals(blocked)
        self._apply_state(self._last_state)

    def _on_interim(self, text: str) -> None:
        self.transcript_area.set_interim(text)

    def _on_execution_step(self,action,status,detail):
        self._executing=status=='running'
        self._apply_state(self._last_state)
    def _on_persistent_task_event(self,event):
        if event.get('status') in ('completed','failed','needs_review','approval_required','cancelled','paused'):
            message='Background task: '+event['status']+'. Review Tasks for receipts.'
            self._controller.status.emit(message)

    def _on_workflow_visual(self,event):
        if event.get('kind')=='activity':
            self._workflow_executing=event.get('status')=='running'
            self._apply_state(self._last_state)
        if self._desktop is not None:
            self._desktop.workflow_event(event)
    def _on_speaker_level(self,level):
        if self.orb.state=='speaking':
            self.orb.set_level(level)
        if self._desktop is not None:
            self._desktop.set_level(level,'speaking')
    def _toggle_floating(self):
        if self._desktop is None:
            from .desktop import DesktopIntegration
            self._desktop=DesktopIntegration(self,enable_native=False)
        self._desktop.toggle()

    def _open_history(self):
        from .history_dialog import HistoryDialog
        HistoryDialog(self._controller,self).exec()

    def _on_mic_diagnostics(self,report):
        if report.get('muted'):
            self.mic_meter.setToolTip('Microphone muted')
            return
        if report.get('calibrating'):
            self.mic_meter.setToolTip('Calibrating microphone and speaker echo path')
            return
        labels=['Microphone diagnostics','Input RMS: '+str(report.get('input_rms')),'Cleaned RMS: '+str(report.get('output_rms')),'Peak: '+str(report.get('peak')),'Noise floor: '+str(report.get('noise_floor')),'Adaptive gain: '+str(report.get('gain'))+'x','Speech detected: '+str(report.get('speech_like'))]
        self.mic_meter.setToolTip(chr(10).join(labels))

    def _on_mic_level(self, level: float) -> None:
        self.mic_meter.setValue(int(level * 100))
        if self.orb.state=='listening':
            self.orb.set_level(level)
        if self._desktop is not None:
            self._desktop.set_level(level,'listening')

    def _on_echo_mode(self, mode: str) -> None:
        self._echo_mode = mode
        self._refresh_chips()

    def _on_echo_guard(self, active: bool) -> None:
        self._echo_active = active
        self._refresh_chips()

    def _refresh_chips(self) -> None:
        """Keep the mic state instantly readable: live / muted / paused by
        the half-duplex echo guard — and show which echo guard is running."""
        muted = self.mute_btn.isChecked() or bool(
            self._controller is not None and self._controller.muted
        )
        gated = self._echo_active and self._echo_mode == "half_duplex"
        if muted:
            self.mic_chip.setText("Mic muted")
            self.mic_chip.setProperty("state", "off")
        elif gated:
            self.mic_chip.setText("Mic paused — echo guard")
            self.mic_chip.setProperty("state", "warn")
        else:
            self.mic_chip.setText("Mic live")
            self.mic_chip.setProperty("state", "on")
        mode_text = _ECHO_MODE_TEXT.get(self._echo_mode, "")
        if self._echo_active and self._echo_mode in ("aec", "half_duplex"):
            self.echo_chip.setText(f"{mode_text} · active")
            self.echo_chip.setProperty("state", "on")
        else:
            self.echo_chip.setText(mode_text)
            self.echo_chip.setProperty("state", "off")
        for chip in (self.mic_chip, self.echo_chip):
            chip.style().unpolish(chip)
            chip.style().polish(chip)

    # ------------------------------------------------------ voice preview
    def _preview_voice(self, voice_name: str) -> None:
        """Audition a voice: a short throwaway live session plays one line
        through the app speaker. The main conversation is left untouched."""
        from ..voice_preview import VoicePreview
        controller = self._controller
        if controller is None:
            return
        if self._preview is not None:
            return  # one preview at a time
        try:
            key = controller._api_key or cfg.load_api_key()
        except cfg.ConfigError as exc:
            QMessageBox.warning(self, "Cera", str(exc))
            return
        controller.stop_speaking()  # never overlap the live conversation
        preview = VoicePreview(voice_name, key, self)
        preview.audio_chunk.connect(self._on_preview_audio)
        preview.done.connect(lambda ok, msg: self._on_preview_done(preview, ok, msg))
        self._preview = preview
        self.status_label.setText(f"Voice preview: {voice_name}…")
        preview.start()

    def _on_preview_audio(self, data: bytes, mime: str) -> None:
        from ..audio import OUTPUT_RATE, parse_pcm_rate, resample_int16
        controller = self._controller
        if controller is None or controller._audio is None:
            return
        rate = parse_pcm_rate(mime, OUTPUT_RATE)
        if rate != OUTPUT_RATE:
            data = resample_int16(data, rate, OUTPUT_RATE)
        controller._audio.speaker.write(data)

    def _on_preview_done(self, preview: VoicePreview, ok: bool, message: str) -> None:
        self._preview = None
        preview.deleteLater()
        if ok:
            self.status_label.setText("Voice preview finished")
        else:
            self.status_label.setText("Voice preview failed")
            QMessageBox.warning(
                self, "Cera", f"Voice preview failed.\n\n{message or 'Check your connection and try again.'}"
            )

    def _on_status(self, text: str) -> None:
        self.status_label.setText(text[:80])

    def _on_connection(self, connected: bool) -> None:
        if connected:
            self.dot.setProperty("state", "connected")
        elif self.orb.state in ("error", "disconnected"):
            self.dot.setProperty("state", "error")
        else:
            self.dot.setProperty("state", "busy")
        self.dot.style().unpolish(self.dot)
        self.dot.style().polish(self.dot)

    def _on_speaking(self, speaking: bool) -> None:
        if not speaking and self.orb.state == "speaking":
            self._apply_state("listening")

    def _on_fatal_error(self, message: str) -> None:
        self.status_label.setText(message[:80])
        self.error_banner.setText(message)
        self.error_banner.setVisible(True)
        self._apply_state("error")
        # A modal only for the one truly user-actionable case: missing key.
        if "GEMINI_API_KEY" in message and not self._shown_error_once:
            self._shown_error_once = True
            self.status_label.setText('Offline mode available. Configure Gemini in Settings to restore voice.')

    def closeEvent(self, event) -> None:  # noqa: N802
        if self._desktop is not None:
            self._desktop.close()
        if self._controller is not None:
            self._controller.shutdown()
        event.accept()


def run(argv: Optional[list[str]] = None) -> int:
    """Launch Cera directly into the desktop interface."""
    from ..controller import CeraController
    import logging

    logging.basicConfig(level=logging.INFO, format="%(name)s: %(message)s")
    from cera_next.security import install_log_filters
    install_log_filters()
    from cera_next.faults import install as install_faults
    try:
        install_faults(cfg.state_dir()/'logs')
    except OSError:
        logging.warning('Runtime log directory unavailable; continuing without file logging')
    if sys.platform == "win32":
        os.environ.setdefault("QT_AUTO_SCREEN_SCALE_FACTOR", "1")
    app = QApplication(argv if argv is not None else sys.argv)
    app.setApplicationName("Cera")
    app.setOrganizationName("CeraNext")
    app.setFont(QFont("Segoe UI", 10))
    app.setStyleSheet(THEME)

    settings = cfg.load_settings()
    controller = CeraController(settings)
    controller.set_muted(True)
    window = MainWindow(controller)
    window._on_muted_changed(True)
    from .desktop import DesktopIntegration
    window._desktop=DesktopIntegration(window)
    window.setWindowIcon(window._desktop._icon())
    if sys.platform=='win32' and len(window._desktop.shortcuts.registered)!=3:
        logging.warning('Some global shortcuts could not be registered; local controls remain available.')
    app.aboutToQuit.connect(controller.shutdown)
    window.show()
    QTimer.singleShot(0,controller.start)

    # Acceptance-testing hook: CERA_AUTOCLOSE_SECONDS=N quits after N seconds
    # so the full stack (window + audio + API) can be smoke-tested headlessly.
    autoclose = os.environ.get("CERA_AUTOCLOSE_SECONDS", "").strip()
    if autoclose:
        try:
            QTimer.singleShot(max(1, int(float(autoclose) * 1000)), app.quit)
        except ValueError:
            pass
    return app.exec()
