"""Settings and the Sync panel."""

from __future__ import annotations

from pathlib import Path

import shiboken6
from PySide6.QtCore import QUrl
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QFileDialog,
    QGridLayout,
    QHBoxLayout,
    QLineEdit,
    QSpinBox,
    QWidget,
)

from app.browser.profile import background_full_speed, set_background_full_speed
from app.config import APP_VERSION, is_safe_web_url, user_data_dir
from app.services.settings import (
    CHATGPT_ATTEMPTS,
    CHATGPT_NO_REPLY_SECONDS,
    CHATGPT_OPEN_SECONDS,
    CHATGPT_PASTE_PAUSE_MS,
    SYNC_HOURS,
)
from app.sync.api_client import ApiError
from app.sync.engine import SyncStatus
from app.ui.context import AppContext, spawn
from app.ui.widgets.common import Modal, ToastHost, button, format_ago, format_datetime, label


def open_folder(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    QDesktopServices.openUrl(QUrl.fromLocalFile(str(path)))


def export_database(ctx: AppContext, parent: QWidget, toasts: ToastHost) -> Path | None:
    """A single-file copy of the local database, for the web page's Import DB button."""
    suggested = str(ctx.settings.downloads_dir / "resume_ai.db")
    target, _ = QFileDialog.getSaveFileName(parent, "Export DB copy", suggested, "SQLite database (*.db)")
    if not target:
        return None
    try:
        path = ctx.store.database.export_copy(Path(target))
    except OSError:
        toasts.show("The copy could not be written there.", "error")
        return None
    toasts.show(f"Database copy saved: {path.name}", "success", "Open folder", lambda: open_folder(path.parent))
    return path


def sync_chip_text(status: SyncStatus) -> str:
    """The sidebar chip: "Synced 12 min ago" / "Syncing…" / "Offline: 3 changes waiting" / "Sync error"."""
    if status.phase == "syncing":
        return "Syncing…"
    if status.phase == "offline":
        waiting = f": {status.pending} change{'s' if status.pending != 1 else ''} waiting" if status.pending else ""
        return f"Offline{waiting}"
    if status.phase == "error":
        return "Sync error"
    if status.last_synced_at is None:
        return "Not synced yet"
    if status.pending:
        return f"{status.pending} change{'s' if status.pending != 1 else ''} waiting"
    return f"Synced {format_ago(status.last_synced_at)}"


def sync_chip_icon(status: SyncStatus) -> tuple[str, str]:
    if status.phase == "syncing":
        return "refresh", "#93C5FD"
    if status.phase == "offline":
        return "cloud-off", "#FBBF24"
    if status.phase == "error":
        return "alert", "#F87171"
    if status.rejected:
        return "alert", "#FBBF24"
    return "cloud-check", "#4ADE80"


def sync_schedule_text(hours: int) -> str:
    return "with no timer" if hours <= 0 else f"every {hours} hour{'s' if hours != 1 else ''}"


class SyncPanel(Modal):
    def __init__(self, parent: QWidget, ctx: AppContext, toasts: ToastHost, sync_now) -> None:  # type: ignore[no-untyped-def]
        super().__init__(parent, 460)
        self.ctx = ctx
        self.toasts = toasts
        self._sync_now = sync_now
        self.add_title("Sync", "Straight with your account's database (Supabase), not through the web app")

        grid = QGridLayout()
        grid.setHorizontalSpacing(16)
        grid.setVerticalSpacing(8)
        self.values: dict[str, object] = {}
        for row, (key, caption) in enumerate(
            (
                ("state", "Status"),
                ("push", "Last push"),
                ("pull", "Last pull"),
                ("pending", "Waiting to sync"),
                ("error", "Last error"),
            )
        ):
            grid.addWidget(label(caption, "FieldLabel"), row, 0)
            value = label("", wrap=True, selectable=True)
            grid.addWidget(value, row, 1)
            self.values[key] = value
        grid.setColumnStretch(1, 1)
        self.body.addLayout(grid)

        self.rejected_title = label("", "FieldLabel")
        self.rejected_list = label("", "Small", wrap=True)
        self.body.addWidget(self.rejected_title)
        self.body.addWidget(self.rejected_list)

        self.body.addWidget(
            label(
                f"Syncs at start-up, at the start and end of each generation run, when you close the app, "
                f"{sync_schedule_text(ctx.settings.sync_every_hours)}, and when you press Sync now. If sync cannot "
                "be used, export a copy of the database and use Import DB on the web app's Generated Resumes page.",
                "Small",
                wrap=True,
            )
        )
        export = button("Export DB copy…", icon_name="download")
        export.clicked.connect(lambda _checked=False: export_database(ctx, self, toasts))
        self.sync_button = button("Sync now", "primary", "refresh")
        self.sync_button.clicked.connect(lambda _checked=False: self._run())
        close = button("Close")
        close.clicked.connect(self.accept)
        self.add_buttons(close, export, self.sync_button)
        self.update_status(ctx.sync.status)

    def update_status(self, status: SyncStatus) -> None:
        words = {"idle": "Up to date", "syncing": "Syncing…", "offline": "Offline", "error": "Error"}
        if status.phase == "idle" and status.pending:
            words["idle"] = "Changes waiting"
        self.values["state"].setText(words.get(status.phase, status.phase))  # type: ignore[attr-defined]
        self.values["push"].setText(  # type: ignore[attr-defined]
            f"{format_datetime(status.last_push_at)} ({format_ago(status.last_push_at)})"
            if status.last_push_at
            else "never"
        )
        self.values["pull"].setText(  # type: ignore[attr-defined]
            f"{format_datetime(status.last_pull_at)} ({format_ago(status.last_pull_at)})"
            if status.last_pull_at
            else "never"
        )
        self.values["pending"].setText(f"{status.pending} change{'s' if status.pending != 1 else ''}")  # type: ignore[attr-defined]
        self.values["error"].setText(status.last_error or "none")  # type: ignore[attr-defined]
        self.sync_button.setEnabled(status.phase != "syncing")

        lines = [f"•  {row.company} - {row.role}: {row.sync_error}" for row in self.ctx.store.rejected_resumes()]
        lines += [
            f"•  Saved job {job.company or '?'} - {job.role or '?'}: {job.sync_error}"
            for job in self.ctx.store.rejected_saved_jobs()
        ]
        self.rejected_title.setVisible(bool(lines))
        self.rejected_list.setVisible(bool(lines))
        if lines:
            self.rejected_title.setText(f"{len(lines)} record(s) the database refused")
            shown = lines[:8] + ([f"…and {len(lines) - 8} more"] if len(lines) > 8 else [])
            self.rejected_list.setText("\n".join(shown))

    def _run(self) -> None:
        self.sync_button.setEnabled(False)
        spawn(self._sync())

    async def _sync(self) -> None:
        status = await self._sync_now()
        if shiboken6.isValid(self) and self.isVisible():  # the panel may have been closed meanwhile
            self.update_status(status)


class SettingsDialog(Modal):
    def __init__(self, parent: QWidget, ctx: AppContext, toasts: ToastHost, sync_now) -> None:  # type: ignore[no-untyped-def]
        super().__init__(parent, 600)
        self.ctx = ctx
        self.toasts = toasts
        self._sync_now = sync_now
        settings = ctx.settings
        self.add_title("Settings", f"Resume AI {APP_VERSION}")

        grid = QGridLayout()
        grid.setHorizontalSpacing(14)
        grid.setVerticalSpacing(10)
        grid.setColumnStretch(1, 1)
        row = 0

        def add(caption: str, widget: QWidget, hint: str = "") -> None:
            nonlocal row
            grid.addWidget(label(caption, "FieldLabel"), row, 0)
            grid.addWidget(widget, row, 1)
            row += 1
            if hint:
                grid.addWidget(label(hint, "Small", wrap=True), row, 1)
                row += 1

        self.web_url = QLineEdit(settings.web_app_url)
        add("Web app URL", self.web_url)

        self.candidate = QLineEdit(settings.candidate_name)
        self.candidate.setPlaceholderText(ctx.user.full_name)
        add("Name on resumes", self.candidate, "Leave empty to use your account's full name.")

        self.interval = QComboBox()
        for hours in SYNC_HOURS:
            self.interval.addItem(
                "Off (start-up, runs, closing and Sync now only)"
                if hours == 0
                else f"Every {hours} hour{'s' if hours != 1 else ''}",
                hours,
            )
        self.interval.setCurrentIndex(max(0, self.interval.findData(settings.sync_every_hours)))
        add("Automatic sync", self.interval, "Besides start-up, each generation run, closing the app and Sync now.")

        self.seconds = QSpinBox()
        self.seconds.setRange(1, 30)
        self.seconds.setSuffix(" s")
        self.seconds.setValue(settings.automation_seconds)
        add("Automation step delay", self.seconds)

        downloads = QWidget()
        downloads_layout = QHBoxLayout(downloads)
        downloads_layout.setContentsMargins(0, 0, 0, 0)
        self.downloads = QLineEdit(str(settings.downloads_dir))
        self.downloads.setReadOnly(True)
        browse = button("Browse…")
        browse.clicked.connect(lambda _checked=False: self._browse())
        downloads_layout.addWidget(self.downloads, 1)
        downloads_layout.addWidget(browse)
        add("Downloads folder", downloads)

        self.period = QComboBox()
        for key, text in (("day", "Day"), ("week", "Week"), ("month", "Month")):
            self.period.addItem(text, key)
        self.period.setCurrentIndex(max(0, self.period.findData(settings.dashboard_period)))
        add("Default Dashboard period", self.period)
        self.body.addLayout(grid)
        self._add_generation(settings)
        self._add_chatgpt_timing(settings)

        tools = QHBoxLayout()
        tools.setSpacing(8)
        sync = button("Sync now", icon_name="refresh")
        sync.clicked.connect(lambda _checked=False: spawn(self._sync_now()))
        folder = button("Open data folder", icon_name="folder")
        folder.clicked.connect(lambda _checked=False: open_folder(user_data_dir(ctx.user.id)))
        export = button("Export DB copy…", icon_name="download")
        export.clicked.connect(lambda _checked=False: export_database(ctx, self, toasts))
        for widget in (sync, folder, export):
            tools.addWidget(widget)
        self.body.addLayout(tools)

        test_row = QHBoxLayout()
        self.test_button = button("Test connection", icon_name="globe")
        self.test_button.clicked.connect(lambda _checked=False: spawn(self.test_connection()))
        test_row.addWidget(self.test_button)
        self.test_result = label("", "Small", wrap=True)
        test_row.addWidget(self.test_result, 1)
        self.body.addLayout(test_row)

        cancel = button("Cancel")
        cancel.clicked.connect(self.reject)
        save = button("Save", "primary")
        save.clicked.connect(lambda _checked=False: self.save())
        self.add_buttons(cancel, save)

    @staticmethod
    def _spin(low: int, high: int, suffix: str, value: int, step: int = 1) -> QSpinBox:
        spin = QSpinBox()
        spin.setRange(low, high)
        spin.setSingleStep(step)
        spin.setSuffix(suffix)
        spin.setValue(max(low, min(high, value)))
        return spin

    def _add_generation(self, settings) -> None:  # type: ignore[no-untyped-def]
        """Settings > Generation: what each ChatGPT reply carries, and how the browser runs."""
        self.body.addWidget(label("Generation", "SectionTitle"))
        self.cover_letter = QCheckBox("Write a cover letter with each resume")
        self.cover_letter.setChecked(settings.write_cover_letter)
        self.site_questions = QCheckBox("Read the job site's application questions and answer them with the resume")
        self.site_questions.setChecked(settings.answer_site_questions)
        self.site_questions.setToolTip("Autopilot uses these answers when it fills the application form.")
        self.full_speed = QCheckBox("Hidden job-site tabs at full speed (more CPU; after a restart)")
        self.full_speed.setChecked(background_full_speed())
        self.full_speed.setToolTip(
            "Off: hidden JobRight and HiringCafe tabs slow down like in Chrome. The ChatGPT tab always keeps running."
        )
        for box in (self.cover_letter, self.site_questions, self.full_speed):
            self.body.addWidget(box)

    def _add_chatgpt_timing(self, settings) -> None:  # type: ignore[no-untyped-def]
        """Settings > ChatGPT timing: every ChatGPT wait, one box per case."""
        self.body.addWidget(label("ChatGPT timing", "SectionTitle"))
        timing = QGridLayout()
        timing.setHorizontalSpacing(12)
        timing.setVerticalSpacing(8)
        timing.setColumnStretch(1, 1)
        timing.setColumnStretch(3, 1)

        self.chat_open = self._spin(1, 30, " min", round(settings.chatgpt_open_seconds / 60))
        self.chat_open.setToolTip("How long a ChatGPT tab may take to load and show its message box.")
        self.chat_start = self._spin(30, 900, " s", settings.chatgpt_no_reply_seconds, 10)
        self.chat_start.setToolTip("After the prompt is sent: how long ChatGPT may take to start answering.")
        self.chat_reply = self._spin(2, 30, " min", round(settings.chatgpt_reply_timeout_seconds / 60))
        self.chat_reply.setToolTip("The longest one whole reply may take.")
        self.chat_attempts = self._spin(1, 10, "", settings.chatgpt_attempts)
        self.chat_attempts.setToolTip("Fresh chats tried for one job before it is set aside.")
        self.chat_pause = self._spin(0, 1000, " ms", settings.chatgpt_paste_pause_ms, 10)
        self.chat_pause.setToolTip(
            "The pause after each pasted slice of the prompt (slices are up to 8,000 characters)."
        )
        defaults = button("Defaults")
        defaults.clicked.connect(lambda _checked=False: self._chatgpt_defaults())

        cells = (
            ("Open wait (page + message box)", self.chat_open),
            ("Reply must start within", self.chat_start),
            ("Whole reply limit", self.chat_reply),
            ("Tries per job (fresh chats)", self.chat_attempts),
            ("Pause after each prompt slice", self.chat_pause),
        )
        for index, (caption, widget) in enumerate(cells):
            row, column = divmod(index, 2)
            timing.addWidget(label(caption, "FieldLabel", wrap=True), row, column * 2)
            timing.addWidget(widget, row, column * 2 + 1)
        timing.addWidget(defaults, 2, 3)
        self.body.addLayout(timing)
        self.body.addWidget(
            label(
                "A sign-in or human check in the ChatGPT tab always waits for you, with no time limit. "
                "When ChatGPT does not open, start or finish in time, the app opens a fresh chat and sends "
                "the prompt again, up to the number of tries.",
                "Small",
                wrap=True,
            )
        )

    def _chatgpt_defaults(self) -> None:
        self.chat_open.setValue(CHATGPT_OPEN_SECONDS // 60)
        self.chat_start.setValue(CHATGPT_NO_REPLY_SECONDS)
        self.chat_reply.setValue(round(self.ctx.config.chatgpt_reply_timeout_seconds / 60))
        self.chat_attempts.setValue(CHATGPT_ATTEMPTS)
        self.chat_pause.setValue(CHATGPT_PASTE_PAUSE_MS)

    def _browse(self) -> None:
        folder = QFileDialog.getExistingDirectory(self, "Downloads folder", self.downloads.text())
        if folder:
            self.downloads.setText(folder)

    def save(self) -> None:
        settings = self.ctx.settings
        url = self.web_url.text().strip().rstrip("/")
        if not is_safe_web_url(url):
            self.test_result.setText("The web app URL must start with https:// (or be a local address).")
            return
        changed_url = url != settings.web_app_url
        settings.web_app_url = url
        settings.candidate_name = self.candidate.text()
        settings.sync_every_hours = int(self.interval.currentData())
        settings.automation_seconds = self.seconds.value()
        settings.downloads_dir = Path(self.downloads.text())
        settings.dashboard_period = str(self.period.currentData())
        settings.chatgpt_open_seconds = self.chat_open.value() * 60
        settings.chatgpt_no_reply_seconds = self.chat_start.value()
        settings.chatgpt_reply_timeout_seconds = self.chat_reply.value() * 60
        settings.chatgpt_attempts = self.chat_attempts.value()
        settings.chatgpt_paste_pause_ms = self.chat_pause.value()
        settings.write_cover_letter = self.cover_letter.isChecked()
        settings.answer_site_questions = self.site_questions.isChecked()
        if self.full_speed.isChecked() != background_full_speed():
            set_background_full_speed(self.full_speed.isChecked())
        if changed_url:
            self.ctx.api.base_url = url
        self.ctx.changed("settings")
        self.accept()

    async def test_connection(self) -> None:
        """Web app reachable, signed in, Groq check available."""
        url = self.web_url.text().strip().rstrip("/")
        if not is_safe_web_url(url):
            # The access token is sent with the request: never to a plain-http address.
            self.test_result.setText("The web app URL must start with https:// (or be a local address).")
            return
        self.test_button.setEnabled(False)
        self.test_result.setText("Testing…")
        # A client of its own: a sync or a validation in flight keeps talking to the saved address.
        probe = self.ctx.api if url == self.ctx.api.base_url else self.ctx.api.with_base_url(url)
        try:
            config = await probe.get_config()
        except ApiError as error:
            if shiboken6.isValid(self):
                self.test_result.setText(f"✗ {error.message}")
            return
        finally:
            if shiboken6.isValid(self):
                self.test_button.setEnabled(True)
        if not shiboken6.isValid(self):
            return
        groq = "AI job check available" if config.get("groqAvailable") else "AI job check not configured on the server"
        self.test_result.setText(f"✓ Web app reachable  ·  ✓ Signed in as {self.ctx.user.email}  ·  {groq}")
