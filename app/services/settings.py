"""Preferences that are remembered between runs.

Kept in an INI file under the app's data folder. App-wide values (the web app
URL) are shared; everything else is per signed-in user, so two people on one
PC keep their own choices. Nothing secret is stored here.
"""

from __future__ import annotations

import uuid
from pathlib import Path
from typing import Any

from PySide6.QtCore import QSettings, QStandardPaths

from app.config import AppConfig, app_data_dir


def default_downloads_dir() -> Path:
    location = QStandardPaths.writableLocation(QStandardPaths.StandardLocation.DownloadLocation)
    return Path(location) if location else Path.home() / "Downloads"


#: The automatic sync timer choices, in hours (0 = off).
SYNC_HOURS = (0, 1, 6, 12, 24)

#: ChatGPT timing defaults (each one can be changed in Settings).
CHATGPT_OPEN_SECONDS = 300  # page load + message box, together
CHATGPT_NO_REPLY_SECONDS = 120  # no reply started after sending
CHATGPT_ATTEMPTS = 3  # fresh chats per job
CHATGPT_PASTE_PAUSE_MS = 20  # pause after each pasted prompt slice


class Settings:
    def __init__(self, config: AppConfig, user_id: str | None = None) -> None:
        self.config = config
        self.user_id = user_id or ""
        path = app_data_dir() / "settings.ini"
        path.parent.mkdir(parents=True, exist_ok=True)
        self._store = QSettings(str(path), QSettings.Format.IniFormat)

    def for_user(self, user_id: str) -> Settings:
        return Settings(self.config, user_id)

    # -- raw access ----------------------------------------------------------------

    def _key(self, name: str, per_user: bool) -> str:
        return f"users/{self.user_id}/{name}" if per_user and self.user_id else f"app/{name}"

    def get(self, name: str, default: Any = None, *, per_user: bool = True) -> Any:
        return self._store.value(self._key(name, per_user), default)

    def set(self, name: str, value: Any, *, per_user: bool = True) -> None:
        self._store.setValue(self._key(name, per_user), value)
        self._store.sync()

    def _int(self, name: str, default: int, low: int, high: int) -> int:
        try:
            value = int(self.get(name, default))
        except (TypeError, ValueError):
            value = default
        return max(low, min(high, value))

    def _bool(self, name: str, default: bool) -> bool:
        value = self.get(name, default)
        if isinstance(value, bool):
            return value
        return str(value).strip().lower() in ("1", "true", "yes")

    # -- app-wide ------------------------------------------------------------------

    @property
    def web_app_url(self) -> str:
        value = str(self.get("web_app_url", "", per_user=False) or "").strip().rstrip("/")
        return value or self.config.web_app_url

    @web_app_url.setter
    def web_app_url(self, value: str) -> None:
        self.set("web_app_url", value.strip().rstrip("/"), per_user=False)

    # -- per user ------------------------------------------------------------------

    @property
    def sidebar_collapsed(self) -> bool:
        return self._bool("sidebar_collapsed", False)

    @sidebar_collapsed.setter
    def sidebar_collapsed(self, value: bool) -> None:
        self.set("sidebar_collapsed", bool(value))

    @property
    def dashboard_period(self) -> str:
        value = str(self.get("dashboard_period", "week"))
        return value if value in ("day", "week", "month") else "week"

    @dashboard_period.setter
    def dashboard_period(self, value: str) -> None:
        self.set("dashboard_period", value)

    @property
    def job_search_mode(self) -> str:
        """Job Search: "auto" saves every job opened on JobRight/HiringCafe; "manual" saves on request."""
        value = str(self.get("job_search_mode", "auto"))
        return value if value in ("auto", "manual") else "auto"

    @job_search_mode.setter
    def job_search_mode(self, value: str) -> None:
        self.set("job_search_mode", value)

    @property
    def jobright_mark_applied(self) -> bool:
        """Job Search: a JobRight job, once saved, is marked "Already Applied" on JobRight (hidden there)."""
        return self._bool("jobright_mark_applied", True)

    @jobright_mark_applied.setter
    def jobright_mark_applied(self, value: bool) -> None:
        self.set("jobright_mark_applied", bool(value))

    @property
    def start_mode(self) -> str:
        value = str(self.get("start_mode", "automation"))
        return value if value in ("automation", "human") else "automation"

    @start_mode.setter
    def start_mode(self, value: str) -> None:
        self.set("start_mode", value)

    @property
    def automation_seconds(self) -> int:
        return self._int("automation_seconds", self.config.automation_step_seconds, 1, 30)

    @automation_seconds.setter
    def automation_seconds(self, value: int) -> None:
        self.set("automation_seconds", int(value))

    @property
    def sync_interval_minutes(self) -> int:
        return self._int("sync_interval_minutes", self.config.sync_interval_minutes, 5, 720)

    @sync_interval_minutes.setter
    def sync_interval_minutes(self, value: int) -> None:
        self.set("sync_interval_minutes", int(value))

    @property
    def sync_every_hours(self) -> int:
        """The automatic sync timer: 0 (off: only start-up, runs, Sync now and closing), 1, 6, 12 or 24."""
        value = self._int("sync_every_hours", 12, 0, 24)
        return value if value in SYNC_HOURS else 12

    @sync_every_hours.setter
    def sync_every_hours(self, value: int) -> None:
        self.set("sync_every_hours", int(value) if int(value) in SYNC_HOURS else 12)

    # -- ChatGPT waits (Settings > ChatGPT timing) ----------------------------------

    @property
    def chatgpt_open_seconds(self) -> int:
        """How long a ChatGPT tab may take to load and show its message box (both together)."""
        return self._int("chatgpt_open_seconds", CHATGPT_OPEN_SECONDS, 10, 1800)

    @chatgpt_open_seconds.setter
    def chatgpt_open_seconds(self, value: int) -> None:
        self.set("chatgpt_open_seconds", int(value))

    @property
    def chatgpt_no_reply_seconds(self) -> int:
        """After sending: how long ChatGPT may take to START answering before a fresh chat is opened."""
        return self._int("chatgpt_no_reply_seconds", CHATGPT_NO_REPLY_SECONDS, 1, 1800)

    @chatgpt_no_reply_seconds.setter
    def chatgpt_no_reply_seconds(self, value: int) -> None:
        self.set("chatgpt_no_reply_seconds", int(value))

    @property
    def chatgpt_reply_timeout_seconds(self) -> int:
        """The longest one whole reply may take."""
        return self._int("chatgpt_reply_timeout_seconds", self.config.chatgpt_reply_timeout_seconds, 1, 3600)

    @chatgpt_reply_timeout_seconds.setter
    def chatgpt_reply_timeout_seconds(self, value: int) -> None:
        self.set("chatgpt_reply_timeout_seconds", int(value))

    @property
    def chatgpt_attempts(self) -> int:
        """Fresh chats tried for one job before it is set aside ("ChatGPT did not answer")."""
        return self._int("chatgpt_attempts", CHATGPT_ATTEMPTS, 1, 10)

    @chatgpt_attempts.setter
    def chatgpt_attempts(self, value: int) -> None:
        self.set("chatgpt_attempts", int(value))

    @property
    def chatgpt_paste_pause_ms(self) -> int:
        """The pause after each prompt slice is pasted, in milliseconds."""
        return self._int("chatgpt_paste_pause_ms", CHATGPT_PASTE_PAUSE_MS, 0, 2000)

    @chatgpt_paste_pause_ms.setter
    def chatgpt_paste_pause_ms(self, value: int) -> None:
        self.set("chatgpt_paste_pause_ms", int(value))

    @property
    def device_id(self) -> str:
        """This PC, for the two-PC job claim. Made once, kept for every account on this PC."""
        value = str(self.get("device_id", "", per_user=False) or "")
        if len(value) < 8:
            value = uuid.uuid4().hex
            self.set("device_id", value, per_user=False)
        return value[:64]

    @property
    def downloads_dir(self) -> Path:
        value = str(self.get("downloads_dir", "") or "")
        return Path(value) if value else default_downloads_dir()

    @downloads_dir.setter
    def downloads_dir(self, value: Path) -> None:
        self.set("downloads_dir", str(value))

    @property
    def candidate_name(self) -> str:
        """The name written on resumes. Empty means "use my account's full name"."""
        return str(self.get("candidate_name", "") or "").strip()

    @candidate_name.setter
    def candidate_name(self, value: str) -> None:
        self.set("candidate_name", value.strip())

    @property
    def write_cover_letter(self) -> bool:
        """Every generated resume comes with a cover letter for the same job."""
        return self._bool("write_cover_letter", True)

    @write_cover_letter.setter
    def write_cover_letter(self, value: bool) -> None:
        self.set("write_cover_letter", bool(value))

    @property
    def answer_site_questions(self) -> bool:
        """Read the job site's application questions and have ChatGPT answer them with the resume."""
        return self._bool("answer_site_questions", True)

    @answer_site_questions.setter
    def answer_site_questions(self, value: bool) -> None:
        self.set("answer_site_questions", bool(value))

    @property
    def run_log_open(self) -> bool:
        return self._bool("run_log_open", False)

    @run_log_open.setter
    def run_log_open(self, value: bool) -> None:
        self.set("run_log_open", bool(value))
