"""The generation run: saved jobs → ChatGPT → validated resume, one job at a time.

The pipeline owns the order of steps and every decision about a job. The
screen is behind the `PipelineHost` interface: the pipeline asks it to show a
review panel, a countdown or an alert and awaits the answer, so the same code
runs in the app and, with a scripted host, in tests.

What it never does: type a password, pass a CAPTCHA, click through a consent
or login wall, or press Submit on an application. A page that needs a person
is handed to the person.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol, TypeVar

from app.automation import ats_api, chatgpt
from app.automation import questions as site_questions
from app.automation.candidate_facts import facts_lines
from app.automation.chat_url import chat_id_from_url
from app.automation.evidence import (
    STRONG_CONFIDENCE,
    Decision,
    Evidence,
    FusedJob,
    ats_evidence,
    fuse,
    page_evidence,
    same_company,
    same_role,
)
from app.automation.extractor import Extraction, click_apply_control, extract_page
from app.automation.job_rules import BLOCK_MESSAGES, MIN_JD_CHARS, site_of, url_key
from app.automation.names import final_names
from app.automation.prompt import compose_prompt, compose_retry_message
from app.browser.browser import BrowserTab, BrowserWidget
from app.browser.jsbridge import JsError, run_js_json
from app.data.models import SavedJob
from app.services.jobcheck import JobCheck, check_job
from app.ui.context import AppContext

log = logging.getLogger(__name__)

T = TypeVar("T")
Mode = Literal["automation", "human"]
CHATGPT_URL = "https://chatgpt.com/"
MAX_JSON_ATTEMPTS = 3
#: After this many jobs in a row that ChatGPT did not answer, the run pauses and asks,
#: instead of working through (and emptying) the whole queue during an outage.
CHATGPT_FAILURES_BEFORE_PAUSE = 3
#: Tries per ChatGPT message (the first, then a fresh chat each time ChatGPT did not answer) and
#: every ChatGPT wait are in Settings > ChatGPT timing (app/services/settings.py has the defaults).
#: The message box gets at least this long, even when the page load used up most of the open wait.
MIN_COMPOSER_SECONDS = 15.0
#: What a person has to do in the ChatGPT tab before the run can go on.
PERSON_MESSAGES = {
    "login": "ChatGPT is asking you to sign in. Sign in in the ChatGPT tab; the run continues by itself.",
    "challenge": (
        'ChatGPT is showing a "verify you are human" check. Complete it in the ChatGPT tab; '
        "the run continues by itself."
    ),
}
#: Only web addresses are stored as an apply URL (the web app refuses anything else).
WEB_SCHEMES: tuple[str, ...] = ("http://", "https://")


class Stopped(Exception):  # noqa: N818
    """The user pressed Stop."""


class Halted(Stopped):
    """Automation: a problem every following job would hit too (ChatGPT not answering, a sign-in
    or a challenge page). The run closes, so the app can start it again later on its own."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class SkipJob(Exception):  # noqa: N818
    """This job ends without a resume; the run goes on."""

    def __init__(self, reason: str, detail: str = "", keep_saved: bool = False) -> None:
        super().__init__(reason)
        self.reason = reason
        self.detail = detail
        self.keep_saved = keep_saved


@dataclass
class ReviewData:
    company: str
    role: str
    jd_text: str
    jd_url: str
    apply_url: str | None
    check: JobCheck | None = None
    #: The page looked like a bare application form; the AI check must confirm the description.
    form_only: bool = False
    #: How role, company and description were decided (sources and confidence).
    fused: FusedJob | None = None


class TakenOver(Exception):  # noqa: N818 - a signal, not an error
    """Human Check: Stop step was pressed; the user finishes this step in the browser."""


@dataclass
class SkipRecord:
    role: str
    company: str
    reason: str
    detail: str = ""


@dataclass
class RunSummary:
    generated: int = 0
    skipped: list[SkipRecord] = field(default_factory=list)
    #: Jobs set aside because their page needed the user; they stay in Saved Jobs.
    attention: list[SkipRecord] = field(default_factory=list)
    stopped: bool = False
    last_resume_id: str | None = None
    #: Why an automatic run closed itself (see Halted); None when it finished or you stopped it.
    halted: str | None = None

    @property
    def processed(self) -> int:
        return self.generated + len(self.skipped) + len(self.attention)


SKIP_LABELS: dict[str, str] = {
    "linkedin": "LinkedIn job",
    "form_only_no_jd": "Application form with no job description",
    "user_cancelled": "Cancelled by you",
    "needs_user_action": "Needs your attention",
    "extraction_failed": "Job details could not be read",
    "chatgpt_failed": "ChatGPT did not answer",
    "invalid_json": "ChatGPT's reply was not a valid resume",
}


def _duration(seconds: float) -> str:
    """60 -> "1 min", 300 -> "5 min", 90 -> "90 s"."""
    whole = int(seconds)
    return f"{whole // 60} min" if whole >= 60 and whole % 60 == 0 else f"{whole} s"


def validation_problem(data: ReviewData, limits: dict[str, int]) -> str | None:
    """Why this job cannot go to ChatGPT yet, in plain words; None when it can."""
    if not data.company.strip():
        return "Company is empty."
    if not data.role.strip():
        return "Role is empty."
    if len(data.company.strip()) > limits["companyMax"]:
        return f"Company must be {limits['companyMax']} characters or fewer."
    if len(data.role.strip()) > limits["roleMax"]:
        return f"Role must be {limits['roleMax']} characters or fewer."
    length = len(data.jd_text.strip())
    if length == 0:
        return "Job description is empty."
    if length < limits["jobDescriptionMin"]:
        return f"Job description is too short: {length} of at least {limits['jobDescriptionMin']} characters."
    if length > limits["jobDescriptionMax"]:
        return f"Job description is too long: {length:,} of at most {limits['jobDescriptionMax']:,} characters."
    if len(data.jd_url) > limits["jobUrlMax"]:
        return "The job URL is too long to store."
    return None


class PipelineHost(Protocol):
    """What the pipeline needs from the screen."""

    browser: BrowserWidget

    def set_step(self, step: int, status: str) -> None: ...

    def log(self, text: str) -> None: ...

    def mark(self, job_id: str, state: str) -> None:
        """state: current | done | skipped | attention | pending"""

    async def review(self, job: SavedJob, data: ReviewData, mode: Mode) -> ReviewData | None:
        """Show the review split. Returns the (possibly edited) data on Next, None on Cancel Job."""

    async def blocked(self, job: SavedJob, message: str, mode: Mode) -> str:
        """A job page needs the user. Returns retry | skip | cancel."""

    async def chatgpt_blocked(self, message: str) -> str:
        """A ChatGPT problem every job would hit (an outage, the usage limit). Returns retry | stop."""

    async def person_needed(self, message: str) -> str:
        """A sign-in or human check in ChatGPT. Returns "continue" or "stop"; cancelled when the
        page clears by itself."""

    async def json_failed(self, attempt: int, issues: list[dict[str, Any]], raw: str, mode: Mode) -> str:
        """Validation failed. Returns retry | skip."""

    async def web_unreachable(self, message: str) -> str:
        """The web app could not validate. Returns retry | stop."""

    async def countdown(self, seconds: int, text: str) -> None:
        """The Automation delay before a step. Raises Stopped if Stop is pressed."""

    async def taken_over(self, step: int, title: str, text: str) -> str:
        """Human Check: the user stopped the automatic part of a step. Returns continue | skip | stop."""

    async def resume_ready(self, resume_id: str, title: str) -> None:
        """Human Check, after a step the user finished: show the saved resume, return on Next job."""


#: The sync at the start of a run waits at most this long.
PRESYNC_SECONDS = 20.0
#: The two-PC claim before each job waits at most this long.
CLAIM_SECONDS = 6.0
#: After this many claims in a row time out, claims are skipped for CLAIM_PAUSE_SECONDS.
CLAIM_TIMEOUTS_BEFORE_PAUSE = 2
CLAIM_PAUSE_SECONDS = 600.0
#: Reading the job site's application questions takes at most this long.
QUESTIONS_SECONDS = 30.0


class Pipeline:
    def __init__(
        self,
        ctx: AppContext,
        host: PipelineHost,
        mode: Mode,
        *,
        include_attention: bool = False,
        include_skipped: bool = False,
        only_ids: Sequence[str] | None = None,
        chatgpt_url: str = CHATGPT_URL,
        auto_restart: bool = False,
    ) -> None:
        self.ctx = ctx
        self.host = host
        self.mode: Mode = mode
        self.include_attention = include_attention
        #: Retry jobs an earlier run skipped (they stay in Saved Jobs, marked "Skipped").
        self.include_skipped = include_skipped
        #: Human Check with jobs ticked in the queue: only these, in queue order. They run even
        #: when skipped before or needing attention (the user picked them).
        self.only_ids: frozenset[str] | None = frozenset(only_ids) if only_ids else None
        self.chatgpt_url = chatgpt_url
        self.cancel = asyncio.Event()
        self.summary = RunSummary()
        self._chat_failures = 0
        #: The jobs of the current run of ChatGPT failures (put back in the queue on a Halt).
        self._chat_failure_jobs: list[tuple[str, SkipRecord | None]] = []
        #: The current job's ChatGPT tab, and its whole prompt (a fresh chat starts with it).
        self._chat_tab: BrowserTab | None = None
        self._prompt = ""
        #: Automation: instead of pausing on a ChatGPT problem and waiting for you, close the
        #: run (Halted) so the app starts it again later.
        self.auto_restart = auto_restart
        self.on_generated: Callable[[str], None] | None = None
        #: The tabs the current job works in: the user cannot close them while it runs.
        self.busy_tabs: set[BrowserTab] = set()
        #: Human Check: "Stop step" was pressed while an automatic step was running.
        self._take_over = asyncio.Event()
        self._pausable = 0
        #: The user finished a step of the current job themselves.
        self._taken_over = False
        #: Called once when the run starts: a sync, so the queue is current before the first job.
        self.before_run: Callable[[], Awaitable[Any]] | None = None
        #: Called before each job with its page key: "ok", "removed" (done or removed on another
        #: PC of this profile) or "claimed" (another PC is generating it right now).
        self.claim: Callable[[str], Awaitable[str]] | None = None
        self._claim_timeouts = 0
        self._claims_paused_until = 0.0
        #: The next job's page, opened in the background while ChatGPT writes (job id, tab).
        self._prefetch: tuple[str, BrowserTab] | None = None
        self._done: set[str] = set()
        #: The current job's own application questions (answered in the same ChatGPT reply).
        self._questions: list[site_questions.Question] = []
        #: How long each step of the current job took, in ms (logged when the job ends).
        self._stages: dict[str, int] = {}

    # -- control ---------------------------------------------------------------------

    def stop(self) -> None:
        """Abort at the next safe point. Nothing half-done is ever saved."""
        self.cancel.set()

    def _check(self) -> None:
        if self.cancel.is_set():
            raise Stopped()

    @property
    def can_take_over(self) -> bool:
        """Human Check, and an automatic step (reading the job, ChatGPT) is running right now."""
        return self.mode == "human" and self._pausable > 0 and not self.cancel.is_set()

    def take_over(self) -> bool:
        """Human Check: stop only the automatic part of the current step; the job stays open
        and the user finishes the step in the browser. False when nothing automatic is running."""
        if not self.can_take_over:
            return False
        self._take_over.set()
        return True

    async def _pausable_run(self, awaitable: Awaitable[T]) -> T:
        """Run an automatic step that Stop step can interrupt (Human Check). Raises TakenOver then."""
        self._take_over.clear()
        self._pausable += 1
        task: asyncio.Future[T] = asyncio.ensure_future(awaitable)
        pause = asyncio.ensure_future(self._take_over.wait())
        stop = asyncio.ensure_future(self.cancel.wait())
        try:
            await asyncio.wait({task, pause, stop}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            pause.cancel()
            stop.cancel()
            self._pausable -= 1
        if task.done():
            return task.result()
        task.cancel()
        with contextlib.suppress(BaseException):
            await task  # let it unwind: its cards close, its JavaScript calls are abandoned
        if self.cancel.is_set():
            raise Stopped()
        self._take_over.clear()
        raise TakenOver()

    async def _sleep(self, seconds: float) -> None:
        try:
            await asyncio.wait_for(self.cancel.wait(), timeout=seconds)
        except TimeoutError:
            return
        raise Stopped()

    async def _race(self, awaitable: Awaitable[T]) -> T:
        """Await something, but give up at once when Stop is pressed."""
        task: asyncio.Future[T] = asyncio.ensure_future(awaitable)
        stop = asyncio.ensure_future(self.cancel.wait())
        try:
            await asyncio.wait({task, stop}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            stop.cancel()
        if not task.done():
            task.cancel()
            raise Stopped()
        return task.result()

    async def _step_delay(self) -> None:
        """Automation: the short countdown shown before every step transition."""
        if self.mode != "automation":
            return
        await self.host.countdown(self.ctx.settings.automation_seconds, "Continuing in {n} seconds…")
        self._check()

    def queue(self) -> list[SavedJob]:
        # Human Check picks jobs needing attention up again; Automation leaves them unless asked.
        # The list is read again before every job, so it is the light one (no job descriptions);
        # `run` loads the one job it is about to work on in full.
        if self.only_ids is not None:
            only = self.only_ids
            jobs = self.ctx.store.queue(include_attention=True, include_skipped=True, light=True)
            return [job for job in jobs if job.id in only]
        return self.ctx.store.queue(
            include_attention=self.include_attention or self.mode == "human",
            include_skipped=self.include_skipped,
            light=True,
        )

    # -- the run ---------------------------------------------------------------------

    async def run(self) -> RunSummary:
        store = self.ctx.store
        done: set[str] = set()
        self._done = done
        try:
            await self._before_run()
            while True:
                self._check()
                picked = next((item for item in self.queue() if item.id not in done), None)
                if picked is None:
                    break
                done.add(picked.id)
                job = store.get_saved_job(picked.id)
                if job is None or job.deleted_at is not None:
                    # Removed between the two reads (here, or by a sync with another PC).
                    self.host.mark(picked.id, "skipped")
                    continue
                claim = await self._claim(job)
                if claim == "removed":
                    # Already generated (or removed) on another PC of this profile.
                    store.apply_removed_jobs([{"urlKey": job.url_key}])
                    self.host.mark(job.id, "skipped")
                    self.host.log("Skipped: already done on another PC")
                    self.ctx.changed("jobs")
                    continue
                if claim == "claimed":
                    self.host.mark(job.id, "skipped")
                    self.host.log("Skipped for now: another PC is generating this job")
                    continue
                self.host.mark(job.id, "current")
                record = SkipRecord(job.role or "Unknown role", job.company or "Unknown company", "")
                try:
                    try:
                        resume_id = await self._process(job)
                    except (SkipJob, Stopped, chatgpt.Cancelled):
                        raise
                    except Exception as error:  # noqa: BLE001 - one job's surprise must not end the run
                        # Type only: an exception message can quote page or resume text.
                        log.error("pipeline.job_failed %s", type(error).__name__)
                        raise SkipJob(
                            "extraction_failed", "an unexpected problem; the job is still saved", keep_saved=True
                        ) from error
                except SkipJob as skip:
                    record.reason, record.detail = skip.reason, skip.detail
                    store.skip_saved_job(
                        job.id,
                        reason=skip.reason,
                        detail=skip.detail,
                        label=SKIP_LABELS.get(skip.reason),
                        keep_saved=skip.keep_saved,
                    )
                    if skip.keep_saved:
                        self.summary.attention.append(record)
                        self.host.mark(job.id, "attention")
                    else:
                        self.summary.skipped.append(record)
                        self.host.mark(job.id, "skipped")
                    self.host.log(f"Skipped: {SKIP_LABELS.get(skip.reason, skip.reason)}")
                    self.ctx.changed("jobs")
                    await self._count_chat_failure(skip.reason == "chatgpt_failed", job.id, record)
                else:
                    self._chat_failures = 0
                    self._chat_failure_jobs.clear()
                    self.summary.generated += 1
                    self.summary.last_resume_id = resume_id
                    self.host.mark(job.id, "done")
                    if self.on_generated is not None:
                        self.on_generated(resume_id)
                    self.ctx.changed("resumes")
                finally:
                    self._log_stages(job, "done" if record.reason == "" else record.reason)
                    self._close_tabs()
                if self.mode == "automation" and any(item.id not in done for item in self.queue()):
                    await self._step_delay()  # before the next job
        except (Stopped, chatgpt.Cancelled) as error:
            self.summary.stopped = True
            if isinstance(error, Halted):
                self.summary.halted = error.reason
                self.host.log(f"Run closed: {error.reason}")
            else:
                self.host.log("Stopped.")
        finally:
            self.busy_tabs.clear()
            self._close_all(keep_prefetch=False)
        return self.summary

    async def _before_run(self) -> None:
        if self.before_run is None:
            return
        try:
            await asyncio.wait_for(self.before_run(), PRESYNC_SECONDS)
        except Exception as error:  # noqa: BLE001 - offline or slow: the run goes on without it
            log.warning("pipeline.presync_skipped %s", type(error).__name__)

    async def _claim(self, job: SavedJob) -> str:
        if self.claim is None:
            return "ok"
        loop = asyncio.get_running_loop()
        if loop.time() < self._claims_paused_until:
            return "ok"  # the server was not answering: the claim is a courtesy, the job goes ahead
        try:
            result = await asyncio.wait_for(self.claim(job.url_key), CLAIM_SECONDS)
            self._claim_timeouts = 0
            return result
        except Exception as error:  # noqa: BLE001 - offline or slow: the job goes ahead
            log.info("pipeline.claim_skipped %s", type(error).__name__)
            if isinstance(error, (TimeoutError, asyncio.TimeoutError)):
                self._claim_timeouts += 1
                if self._claim_timeouts >= CLAIM_TIMEOUTS_BEFORE_PAUSE:
                    self._claims_paused_until = loop.time() + CLAIM_PAUSE_SECONDS
                    self._claim_timeouts = 0
                    log.info("pipeline.claims_paused seconds=%d", int(CLAIM_PAUSE_SECONDS))
            return "ok"

    async def _count_chat_failure(self, failed: bool, job_id: str = "", record: SkipRecord | None = None) -> None:
        if not failed:
            return
        self._chat_failures += 1
        if job_id:
            self._chat_failure_jobs.append((job_id, record))
        if self._chat_failures < CHATGPT_FAILURES_BEFORE_PAUSE:
            return
        self._chat_failures = 0
        message = f"ChatGPT has not answered {CHATGPT_FAILURES_BEFORE_PAUSE} jobs in a row."
        if self.auto_restart:
            # ChatGPT was the problem, not these jobs: they go back in the queue for the next run.
            restored = self._chat_failure_jobs[:]
            self._chat_failure_jobs.clear()
            self.ctx.store.unskip_saved_jobs([job_id for job_id, _record in restored])
            records = [id(record) for _job_id, record in restored if record is not None]
            self.summary.skipped = [item for item in self.summary.skipped if id(item) not in records]
            for restored_id, _record in restored:
                self.host.mark(restored_id, "pending")
            self.ctx.changed("jobs")
            raise Halted(message)
        self._chat_failure_jobs.clear()
        await self._chatgpt_problem(message)

    async def _chatgpt_problem(self, message: str, cause: BaseException | None = None) -> None:
        """A ChatGPT problem every following job would hit too. Human Check (or Automation
        without auto-restart): pause and ask; Automation: close the run for a restart later."""
        if self.auto_restart:
            raise Halted(message) from cause
        self.host.log(f"Paused: {message}")
        if await self.host.chatgpt_blocked(message) != "retry":
            raise Stopped() from cause

    def _close_tabs(self) -> None:
        self.busy_tabs.clear()
        self._close_all()

    def _close_all(self, keep_prefetch: bool = True) -> None:
        # The generator's browser belongs to the run: every tab a job opened (pop-ups included) goes,
        # except the next job's page loading in the background.
        keep = self._prefetch[1] if (keep_prefetch and self._prefetch is not None) else None
        try:
            for view in self.host.browser.views():
                if view is not keep:
                    self.host.browser.close_tab(view)
        except RuntimeError:
            pass
        if not keep_prefetch:
            self._prefetch = None

    # -- the next job's page, loaded while ChatGPT writes ------------------------------

    def _prefetch_next(self, current: SavedJob) -> None:
        """Automation: open the next job's page in a background tab while ChatGPT writes this reply."""
        if self.mode != "automation" or self._prefetch is not None:
            return
        try:
            upcoming = next(
                (item for item in self.queue() if item.id not in self._done and item.id != current.id), None
            )
        except Exception:  # noqa: BLE001 - a read problem only means no head start
            return
        if upcoming is None or not upcoming.url or not upcoming.url.startswith(WEB_SCHEMES):
            return
        try:
            view = self.host.browser.add_tab(upcoming.url, foreground=False)
        except RuntimeError:
            return
        self._prefetch = (upcoming.id, view)
        log.info("pipeline.prefetch job=%s", upcoming.id[:8])

    def _adopt_prefetch(self, job: SavedJob) -> BrowserTab | None:
        """The page opened ahead of time for this job, if it is still there."""
        if self._prefetch is None:
            return None
        job_id, view = self._prefetch
        self._prefetch = None
        try:
            alive = self.host.browser.tabs.indexOf(view) >= 0
        except RuntimeError:
            alive = False
        if job_id != job.id or not alive:
            if alive:
                with contextlib.suppress(RuntimeError):
                    self.host.browser.close_tab(view)
            return None
        self.busy_tabs.add(view)
        with contextlib.suppress(RuntimeError):
            self.host.browser.show_tab(view)
        return view

    def _open(self, url: str) -> BrowserTab:
        view = self.host.browser.add_tab(url)
        self.busy_tabs.add(view)
        return view

    # -- one job ---------------------------------------------------------------------

    @contextlib.contextmanager
    def _stage(self, name: str) -> Any:
        """Time one step of the current job (logged with the job's other steps when it ends)."""
        started = asyncio.get_running_loop().time()
        try:
            yield
        finally:
            ms = int((asyncio.get_running_loop().time() - started) * 1000)
            self._stages[name] = self._stages.get(name, 0) + ms

    def _log_stages(self, job: SavedJob, outcome: str) -> None:
        if self._stages:
            parts = " ".join(f"{name}={ms}" for name, ms in self._stages.items())
            log.info("pipeline.stages job=%s outcome=%s %s", job.id[:8], outcome, parts)
        self._stages = {}

    async def _collect_questions(self, tab: BrowserTab | None, urls: Sequence[str]) -> None:
        """The job site's own application questions, for ChatGPT to answer with the resume. Never raises."""
        if not self.ctx.settings.answer_site_questions or self._questions:
            return
        clean_urls = [u for u in urls if isinstance(u, str) and u.startswith(WEB_SCHEMES)]
        with self._stage("questions"):
            try:
                found = await asyncio.wait_for(self._find_questions(tab, clean_urls), QUESTIONS_SECONDS)
            except TimeoutError:
                found = []
                log.info("questions.timeout")
            except (Stopped, TakenOver):
                raise
            except Exception as error:  # noqa: BLE001 - questions are extra; the resume goes on without them
                found = []
                log.info("questions.failed %s", type(error).__name__)
        self._questions = found
        if found:
            self.host.log(f"Application questions: {len(found)} (answered with the resume)")
        log.info("questions.found count=%d", len(found))

    async def _find_questions(self, tab: BrowserTab | None, urls: list[str]) -> list[site_questions.Question]:
        found = await site_questions.api_questions(urls)
        if found:
            return found
        if tab is not None:
            with contextlib.suppress(JsError):
                raw = await run_js_json(tab.page(), site_questions.QUESTIONS_JS, timeout=8.0)
                page = site_questions.parse_page_questions(raw)
                # A real form shows its standard fields too (name, email, resume): then its questions count.
                if len(page) >= 3:
                    return site_questions.finish(page)
        for url in site_questions.form_urls(urls):
            self._check()
            form_tab = self._open(url)
            try:
                await form_tab.wait_loaded(20.0)
                await asyncio.sleep(2.5)  # client-rendered forms mount after "loaded"
                raw = await run_js_json(form_tab.page(), site_questions.QUESTIONS_JS, timeout=8.0)
                page = site_questions.parse_page_questions(raw)
                if len(page) >= 3:
                    return site_questions.finish(page)
            except JsError:
                pass
            finally:
                self.busy_tabs.discard(form_tab)
                with contextlib.suppress(RuntimeError):
                    self.host.browser.close_tab(form_tab)
        return []

    async def _process(self, job: SavedJob) -> str:
        host = self.host
        self._taken_over = False
        self._questions = []
        self._stages = {}
        # A job typed in by hand (Saved Jobs → Add job): what was typed is what counts.
        typed = job.source_site == "manual"
        if typed and not job.url:
            host.set_step(1, "Using the job you typed in…")
            host.log("Job: typed in by hand · no page to open")
            data = ReviewData(job.company or "", job.role or "", job.jd_text or "", "", None)
        else:
            host.set_step(1, "Opening the job page…")
            host.log(f"Job: {site_of(job.url)} · opening")
            try:
                with self._stage("read"):
                    data = await self._pausable_run(self._resolve(job))
            except TakenOver:
                data = await self._take_over_reading(job)
            if typed:
                data.company = job.company or data.company
                data.role = job.role or data.role
                data.jd_text = job.jd_text or data.jd_text
                data.form_only = False
        self._check()

        if not typed:
            with self._stage("check"):
                await self._check_role_and_company(data)
            self._check()

        host.set_step(1, "Review the extracted information")
        with self._stage("review"):
            reviewed = await host.review(job, data, self.mode)
        self._check()
        if reviewed is None:
            raise SkipJob("user_cancelled")
        problem = validation_problem(reviewed, self.ctx.limits)
        if problem is not None:
            # Human Check never gets here (the panel refuses Next); Automation sets the job aside.
            raise SkipJob("needs_user_action", problem.rstrip("."), keep_saved=True)

        with self._stage("chatgpt"):
            reply, chat_tab = await self._generate(job, reviewed)
        with self._stage("validate"):
            resume, chat_tab = await self._validate(reply, chat_tab)
        if self._questions and not resume.get("applicationAnswers"):
            host.log("ChatGPT did not answer the application questions; Autopilot will write them.")

        host.set_step(3, "Saving…")
        chat_url = await self._conversation_url(chat_tab)
        self._check()  # Stop pressed during the last wait: nothing is saved
        name = str((resume.get("contact") or {}).get("fullName") or "").strip() or self.ctx.candidate_name
        saved = self.ctx.store.save_generated(
            saved_job_id=job.id,
            candidate_name=name[:120],
            role=reviewed.role.strip(),
            company=reviewed.company.strip(),
            jd_url=reviewed.jd_url,
            apply_url=reviewed.apply_url,
            source_url=job.url,
            url_key=job.url_key or url_key(job.url),
            jd_text=reviewed.jd_text.strip(),
            chat_url=chat_url,
            chat_id=chat_id_from_url(chat_url),
            resume_json=json.dumps(resume, ensure_ascii=False),
        )
        host.log("Saved.")
        if self._taken_over and self.mode == "human":
            # You finished a step yourself: see the resume before the next job starts.
            await host.resume_ready(saved.id, f"{reviewed.role.strip()} at {reviewed.company.strip()}")
            self._check()
        return saved.id

    async def _check_role_and_company(self, data: ReviewData) -> None:
        """The AI check (through the web app; it falls back to the page's own values when unreachable)."""
        host = self.host
        host.set_step(1, "Checking role and company…")
        review_tab = self.host.browser.current()
        facts = _Facts(data, review_tab.title() if review_tab is not None else "")
        data.check = await self._race(check_job(self.ctx.api, facts))
        if data.form_only and (
            data.check.unchecked or not data.check.is_job_posting or not data.check.has_job_description
        ):
            # The page looked like a bare application form, and the AI check did not overrule that.
            raise SkipJob("form_only_no_jd")
        # The AI check corrects role and company, except where strong sources already agree:
        # then a different answer from the model is noted, not applied.
        fused = data.fused
        if data.check.role:
            keep = fused is not None and fused.role.confidence >= STRONG_CONFIDENCE and bool(data.role)
            if keep and not same_role(data.check.role, data.role):
                host.log(f"Kept the role from {fused.role.source if fused else 'the page'} over the AI check.")
            elif not keep:
                data.role = data.check.role
        if data.check.company:
            keep = fused is not None and fused.company.confidence >= STRONG_CONFIDENCE and bool(data.company)
            if keep and not same_company(data.check.company, data.company):
                host.log(f"Kept the company from {fused.company.source if fused else 'the page'} over the AI check.")
            elif not keep:
                data.company = data.check.company
        data.role, data.company = final_names(data.role, data.company, data.jd_url, data.apply_url)

    # -- Human Check: the user finishes a step -------------------------------------------

    async def _take_over_reading(self, job: SavedJob) -> ReviewData:
        """Stop step while reading the job: the user opens or fixes the page, the app reads it."""
        host = self.host
        self._taken_over = True
        host.log("Stopped reading the job: you finish this step.")
        text = (
            "Open the job's page in the browser (the real job site, say), then press Continue: the app "
            "reads the page in front, and you check the details next."
        )
        while True:
            host.set_step(1, "Waiting for you: open the job page, then Continue")
            action = await host.taken_over(1, "Automatic reading stopped", text)
            self._check()
            if action == "stop":
                raise Stopped()
            if action != "continue":
                raise SkipJob("user_cancelled", "Skipped after you took over")
            tab = host.browser.current()
            listing = Evidence("listing", role=job.role or "", company=job.company or "", description=job.jd_text or "")
            if tab is None:
                fused = self._fuse(listing, [], [])
                return self._review(fused, job.url, None)
            host.set_step(1, "Reading the page in front…")
            try:
                page = await self._race(extract_page(tab.page()))
            except (Stopped, chatgpt.Cancelled):
                raise
            except Exception as error:  # noqa: BLE001 - an unreadable page: try again or type it in
                log.warning("pipeline.takeover_read_failed %s", type(error).__name__)
                text = "That page could not be read. Open the job page in the browser, then press Continue."
                continue
            url = page.url or tab.current_url() or job.url
            if site_of(url) == "linkedin":
                text = "LinkedIn pages cannot be used. Open the job on its own site, then press Continue."
                continue
            fused = self._fuse(listing, page_evidence(page, boost=0.1), [])
            apply_url = url if url.startswith(WEB_SCHEMES) and site_of(url) not in ("jobright", "linkedin") else None
            # You chose this page: the "bare form" rule does not apply; the review shows what was read.
            return self._review(fused, url, apply_url, fallback=page)

    async def _take_over_chat(self, tab: BrowserTab) -> tuple[str, BrowserTab]:
        """Stop step in ChatGPT: the user finishes the reply, the app reads ChatGPT's latest reply."""
        host = self.host
        self._taken_over = True
        host.log("Stopped the ChatGPT step: you finish it.")
        host.browser.show_tab(tab)
        text = (
            "Finish it yourself in ChatGPT (send, regenerate or edit the reply), then press Continue: the "
            "app reads ChatGPT's latest reply, checks it and shows the resume."
        )
        while True:
            host.set_step(2, "Waiting for you: finish in ChatGPT, then Continue")
            action = await host.taken_over(2, "Automatic ChatGPT step stopped", text)
            self._check()
            if action == "stop":
                raise Stopped()
            if action != "continue":
                raise SkipJob("user_cancelled", "Skipped after you took over")
            front = host.browser.current()
            view = front if front is not None and chatgpt.conversation_url(front.page()) else tab
            try:
                reply = await self._race(chatgpt.read_latest_reply(view.page()))
            except (Stopped, chatgpt.Cancelled):
                raise
            except chatgpt.ChatGPTError:
                reply = ""
            if reply.strip():
                host.log(f"Reply: {len(reply):,} characters (read after you finished)")
                return reply, view
            text = "No ChatGPT reply was found on the page in front. Finish the reply in ChatGPT, then press Continue."

    # -- step 1: the real job page -----------------------------------------------------

    async def _load(self, job: SavedJob, tab: BrowserTab) -> None:
        """Wait for a tab to load; a timeout is a blocked page like any other."""
        while not await self._race(tab.wait_loaded(self.ctx.config.page_load_timeout_seconds)):
            self._check()
            await self._blocked(job, BLOCK_MESSAGES["timeout"])
            tab.stop()
            await self._sleep(0.3)  # let the aborted load report itself before the new one starts
            tab.reload()

    async def _blocked(self, job: SavedJob, message: str) -> None:
        """Hand a blocked page to the user. Returns when they ask to retry; raises SkipJob otherwise."""
        self.host.log(f"Needs attention: {message}")
        action = await self.host.blocked(job, message, self.mode)
        self._check()
        if action == "retry":
            return
        if action == "cancel":
            raise SkipJob("user_cancelled")
        raise SkipJob("needs_user_action", message, keep_saved=True)

    async def _read(self, job: SavedJob, tab: BrowserTab, *, tolerate_blocked: bool = False) -> Extraction:
        """Read a job page, involving the user for as long as it is blocked."""
        while True:
            self._check()
            extraction = await extract_page(tab.page())
            if not extraction.blocked or tolerate_blocked:
                return extraction
            message = BLOCK_MESSAGES.get(extraction.block_reason or "", "page needs your attention")
            await self._blocked(job, message)

    async def _resolve(self, job: SavedJob) -> ReviewData:
        tab = self._adopt_prefetch(job) or self._open(job.url)
        await self._load(job, tab)
        self._check()
        listing = Evidence("listing", role=job.role or "", company=job.company or "", description=job.jd_text or "")

        if site_of(job.url) != "jobright":
            page = await self._read(job, tab)
            if page.is_linkedin or site_of(page.url) == "linkedin":
                raise SkipJob("linkedin")
            ats = await self._ats([page.url, *page.ats_urls, *page.apply_links])
            await self._collect_questions(tab, [page.url or job.url, *page.ats_urls, *page.apply_links])
            fused = self._fuse(listing, page_evidence(page, boost=0.1), ats)
            url = page.url or job.url
            if not page.has_jd and not self._structured_jd(fused):
                saved = listing.description.strip()
                if len(saved) >= MIN_JD_CHARS:
                    # Saved by hand (Job Search manual mode) with its description: the page no
                    # longer shows it (signed out, closed posting, a form), the saved copy stands.
                    self.host.log("Using the job description saved with this job.")
                    fused.jd = Decision(value=saved, source="listing", confidence=0.7)
                    return self._review(fused, url, None, fallback=page)
                # A page that looks form-only but still has some text gets a second opinion
                # from the AI check (in `_process`); anything else ends here.
                if page.form_only and len(page.jd_text.strip()) >= MIN_JD_CHARS:
                    return self._review(fused, url, None, form_only=True, fallback=page)
                if page.form_only:
                    raise SkipJob("form_only_no_jd")
                raise SkipJob("extraction_failed", "no job description was found on the page")
            return self._review(fused, url, None, fallback=page)

        # ---- a jobright job: read jobright's own description first ----
        # The order here is the one that has always worked: read jobright, press its Apply
        # control straight away, follow the real site. The extra sources (ATS API, fusion)
        # are only consulted afterwards, so nothing delays or changes the Apply step.
        jobright = await self._read(job, tab)
        if jobright.linkedin_source:
            raise SkipJob("linkedin")
        jobright_evidence = page_evidence(jobright)
        jobright_url = jobright.url or job.url
        # The original posting's address from jobright's own data: the final site to apply on
        # when the Apply control cannot be followed.
        external = self._external_link(jobright)

        self.host.set_step(1, "Opening the real job site…")
        before = set(self.host.browser.views())
        # The Apply control is only ever pressed on jobright's own page (it opens the real job
        # site). On any other site a button called "Apply" is the application itself.
        on_jobright = site_of(tab.current_url()) == "jobright"
        if not on_jobright or not await click_apply_control(tab.page()):
            self.host.log("No Apply button found; using JobRight's description.")
            ats = await self._ats([*jobright.ats_urls, *jobright.apply_links])
            return self._require_jd(self._review(self._fuse(listing, jobright_evidence, ats), jobright_url, external))

        real_tab = await self._wait_new_tab(before, 8.0)
        if real_tab is not None:
            self.busy_tabs.add(real_tab)
        if real_tab is None and site_of(tab.current_url()) != "jobright":
            real_tab = tab  # Apply went to the real site in the same tab
        if real_tab is None:
            self.host.log("Apply did not open the real site; using JobRight's description.")
            ats = await self._ats([*jobright.ats_urls, *jobright.apply_links])
            return self._require_jd(self._review(self._fuse(listing, jobright_evidence, ats), jobright_url, external))
        await self._race(real_tab.wait_loaded(self.ctx.config.page_load_timeout_seconds))
        self._check()
        if site_of(real_tab.current_url()) == "linkedin":
            raise SkipJob("linkedin")

        # A blocked or form-only real site is not a problem here: jobright's description stands in.
        real = await self._read(job, real_tab, tolerate_blocked=True)
        if real.is_linkedin:
            raise SkipJob("linkedin")
        real_url = real.url or real_tab.current_url()
        real_ok = not real.blocked
        ats = await self._ats([real_url, *real.ats_urls, *jobright.ats_urls, *jobright.apply_links])
        await self._collect_questions(
            real_tab if real_ok else None, [real_url, *real.ats_urls, *jobright.ats_urls, *jobright.apply_links]
        )
        evidence = [*jobright_evidence, *(page_evidence(real, boost=0.1) if real_ok else [])]
        fused = self._fuse(listing, evidence, ats)
        apply_url = real_url if real_url.startswith(WEB_SCHEMES) else external
        if (real_ok and real.has_jd) or self._structured_jd(fused):
            return self._require_jd(self._review(fused, real_url, apply_url))

        self.host.browser.show_tab(tab)
        return self._require_jd(self._review(fused, jobright_url, apply_url))

    @staticmethod
    def _external_link(page: Extraction) -> str | None:
        """The first apply link on a jobright page that leads off jobright (and not to LinkedIn)."""
        return page.external_apply_url()

    async def _ats(self, urls: list[str]) -> list[Evidence]:
        """The posting from its ATS's public API, when one of these addresses is an ATS posting."""
        if not ats_api.candidate_refs(url for url in urls if url):
            return []
        self._check()
        try:
            posting = await self._race(ats_api.lookup([url for url in urls if url]))
        except SkipJob:
            raise
        except Exception:  # noqa: BLE001 - a failing API only means one source fewer
            log.info("ats.lookup_failed")
            return []
        if posting is None:
            return []
        self.host.log(f"Read the posting from {posting.provider}'s job API.")
        return [ats_evidence(posting)]

    def _fuse(self, listing: Evidence, page: list[Evidence], ats: list[Evidence]) -> FusedJob:
        fused = fuse([listing, *page, *ats])
        self.host.log(f"Sources: {fused.summary()}")
        return fused

    @staticmethod
    def _structured_jd(fused: FusedJob) -> bool:
        """The description came from data (an API, the page's JSON), not from reading the layout."""
        return fused.jd.source in ("ats", "net", "state", "ldjson") and len(fused.jd.value) >= MIN_JD_CHARS

    @staticmethod
    def _review(
        fused: FusedJob,
        url: str,
        apply_url: str | None,
        *,
        form_only: bool = False,
        fallback: Extraction | None = None,
    ) -> ReviewData:
        jd = fused.jd.value or (fallback.jd_text if fallback else "")
        return ReviewData(
            fused.company.value or (fallback.company if fallback else ""),
            fused.role.value or (fallback.role if fallback else ""),
            jd,
            url,
            apply_url,
            form_only=form_only,
            fused=fused,
        )

    @staticmethod
    def _require_jd(data: ReviewData) -> ReviewData:
        if len(data.jd_text.strip()) < 100:
            raise SkipJob("extraction_failed", "no job description was found on the page")
        return data

    async def _wait_new_tab(self, before: set[BrowserTab], timeout: float) -> BrowserTab | None:
        waited = 0.0
        while waited < timeout:
            fresh = [view for view in self.host.browser.views() if view not in before]
            if fresh:
                return fresh[-1]
            await self._sleep(0.2)
            waited += 0.2
        return None

    # -- step 2: ChatGPT ----------------------------------------------------------------

    async def _chat_ready(self, tab: BrowserTab, timeout: float | None = None) -> None:
        """Wait for ChatGPT's message box. A sign-in or human check waits for you (no time limit).

        `timeout` is what is left of the open wait (Settings: "ChatGPT open wait"); after a
        sign-in or human check the message box gets the whole open wait again."""
        full = float(self.ctx.settings.chatgpt_open_seconds)
        wait = full if timeout is None else max(MIN_COMPOSER_SECONDS, timeout)
        while True:
            self._check()
            try:
                await chatgpt.wait_for_composer(tab.page(), timeout=wait, cancel=self.cancel)
                return
            except chatgpt.ChatGPTBlocked as blocked:
                await self._wait_for_person(tab, blocked.reason)
                wait = full

    async def _wait_for_person(self, tab: BrowserTab, reason: str) -> None:
        """A sign-in or a human check (Cloudflare): only a person can do it, and a new chat would
        hit it too. The job waits, with no time limit, in both modes: the ChatGPT tab comes to
        the front, an alert says what to do, and the run carries on by itself as soon as ChatGPT
        is usable again (or when you press Continue now). The app never clicks the check itself."""
        host = self.host
        message = PERSON_MESSAGES.get(reason, PERSON_MESSAGES["challenge"])
        host.log(f"Waiting for you: {message}")
        host.set_step(2, "Waiting for you in the ChatGPT tab…")
        with contextlib.suppress(RuntimeError):
            host.browser.show_tab(tab)
        clear = asyncio.ensure_future(chatgpt.wait_until_clear(tab.page(), cancel=self.cancel))
        ask = asyncio.ensure_future(host.person_needed(message))
        try:
            done, _pending = await asyncio.wait({clear, ask}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for task in (clear, ask):
                if not task.done():
                    task.cancel()
            await asyncio.gather(clear, ask, return_exceptions=True)
        if ask in done and not ask.cancelled() and ask.exception() is None and ask.result() == "stop":
            raise Stopped()
        if clear in done and not clear.cancelled() and isinstance(clear.exception(), chatgpt.Cancelled):
            raise Stopped()
        self._check()
        host.log("ChatGPT is ready again; continuing.")

    def _reopen_chat(self) -> BrowserTab:
        """Close the ChatGPT tab and open a fresh chat."""
        old = self._chat_tab
        if old is not None:
            self.busy_tabs.discard(old)
            with contextlib.suppress(RuntimeError):
                self.host.browser.close_tab(old)
        self._chat_tab = self._open(self.chatgpt_url)
        return self._chat_tab

    async def _generate(self, job: SavedJob, data: ReviewData) -> tuple[str, BrowserTab]:
        host = self.host
        assets = self.ctx.store.assets()
        facts: list[str] | None = None
        if self._questions or self.ctx.settings.write_cover_letter:
            # Owner (2026-12-04): the platform profile's facts, so answers are never guesses or placeholders.
            profile = await self.ctx.candidate_profile()
            facts = facts_lines(profile)
            host.log("Candidate facts: profile" if profile else "Candidate facts: profile not available (rules only)")
        prompt = compose_prompt(
            prompt_text=assets.prompt_text or "",
            original_resume_text=assets.original_resume_text,
            candidate_name=self.ctx.candidate_name,
            role=data.role,
            company=data.company,
            job_url=data.jd_url,
            jd_text=data.jd_text,
            output_schema=self.ctx.output_schema,
            cover_letter=self.ctx.settings.write_cover_letter,
            questions=site_questions.prompt_section(self._questions) if self._questions else None,
            candidate_facts=facts,
        )

        host.set_step(2, "Opening ChatGPT…")
        self._prefetch_next(job)
        self._prompt = prompt
        self._chat_tab = self._open(self.chatgpt_url)
        host.log(f"Prompt: {len(prompt):,} characters")
        try:
            reply = await self._pausable_run(self._exchange(prompt))
        except TakenOver:
            reply, tab = await self._take_over_chat(self._chat_tab)
            self._chat_tab = tab
        else:
            host.log(f"Reply: {len(reply):,} characters")
        await self._step_delay()  # ② → ③
        return reply, self._chat_tab

    async def _exchange(self, message: str) -> str:
        """Send one message in the ChatGPT tab and return ChatGPT's reply.

        - A sign-in or human check, at ANY point: wait for you (see _wait_for_person), then
          send again. The job is not skipped and nothing counts as a failure.
        - ChatGPT took the prompt but did not answer (no reply started in time, its
          "something went wrong" notice, the whole-reply limit, a page that would not load and
          show its message box within the open wait, or would not send): close the tab, open a
          fresh chat and send the whole prompt again, up to "Tries per job" times in all. Then
          the job is set aside ("ChatGPT did not answer"). Every one of these limits is in
          Settings > ChatGPT timing (defaults: 5 min open, 2 min to start, 9 min reply, 3 tries).
        - ChatGPT's usage limit: a new chat will not help, so it is handled like an outage.
        """
        host = self.host
        settings = self.ctx.settings
        attempts = settings.chatgpt_attempts
        loop = asyncio.get_running_loop()
        attempt = 1
        while True:
            self._check()
            tab = self._chat_tab
            assert tab is not None
            try:
                # One open wait covers both the page load and the message box.
                open_seconds = float(settings.chatgpt_open_seconds)
                opened_at = loop.time()
                if not await self._race(tab.wait_loaded(open_seconds)):
                    raise chatgpt.ChatGPTError(f"ChatGPT did not load within {_duration(open_seconds)}")
                self._check()
                await self._chat_ready(tab, open_seconds - (loop.time() - opened_at))
                waited = loop.time() - opened_at
                if waited >= 30:
                    host.log(f"ChatGPT was ready after {int(waited)} s")
                if message is not self._prompt and await chatgpt.count_replies(tab.page()) == 0:
                    message = self._prompt  # the chat was reset (a check reloaded it): start over
                baseline = await chatgpt.submit_prompt(
                    tab.page(),
                    message,
                    on_progress=lambda text: host.set_step(2, text),
                    cancel=self.cancel,
                    pause_ms=settings.chatgpt_paste_pause_ms,
                )
                return await chatgpt.wait_for_reply(
                    tab.page(),
                    baseline,
                    float(settings.chatgpt_reply_timeout_seconds),
                    on_progress=lambda text: host.set_step(2, text),
                    cancel=self.cancel,
                    no_reply_seconds=float(settings.chatgpt_no_reply_seconds),
                )
            except chatgpt.Cancelled as cancelled:
                raise Stopped() from cancelled
            except chatgpt.ChatGPTBlocked as blocked:
                await self._wait_for_person(tab, blocked.reason)
            except chatgpt.UsageLimit as limit:
                await self._chatgpt_problem("ChatGPT says its usage limit is reached.", limit)
            except chatgpt.ChatGPTError as error:
                # A sign-in or check behind the failure needs you, not a new chat.
                reason = await chatgpt.detect_blocked(tab.page())
                if reason is not None:
                    await self._wait_for_person(tab, reason)
                    continue
                if isinstance(error, chatgpt.ReplyTimeout):
                    what = "ChatGPT did not finish its reply in time"
                else:
                    # The driver's messages are fixed sentences (no page or prompt text).
                    what = str(error).rstrip(". ")[:200] or "ChatGPT did not answer"
                if attempt >= attempts:
                    raise SkipJob("chatgpt_failed", what) from error
                attempt += 1
                host.log(f"{what}; reopening ChatGPT (attempt {attempt} of {attempts})")
                host.set_step(2, f"Reopening ChatGPT (attempt {attempt} of {attempts})…")
                self._reopen_chat()
                message = self._prompt  # a fresh chat needs the whole prompt

    # -- step 3: validate ---------------------------------------------------------------

    def _check_resume(self, reply: str) -> dict[str, Any]:
        """Check the reply against the resume format, here on this PC (the web app's rules)."""
        return self.ctx.check_resume(reply)

    async def _validate(self, reply: str, tab: BrowserTab) -> tuple[dict[str, Any], BrowserTab]:
        host = self.host
        for attempt in range(1, MAX_JSON_ATTEMPTS + 1):
            self._check()
            host.set_step(3, f"Validating the resume (attempt {attempt} of {MAX_JSON_ATTEMPTS})…")

            if not chatgpt.contains_json_object(reply):
                issues: list[dict[str, Any]] = [
                    {"path": "(root)", "message": "The reply does not contain a JSON object."}
                ]
            else:
                result = self._check_resume(reply[: self.ctx.limits["modelOutputMax"]])
                if result.get("ok") and isinstance(result.get("resume"), dict):
                    # The NORMALISED resume (trimmed, unknown keys removed), not ChatGPT's raw text.
                    return dict(result["resume"]), tab
                issues = [item for item in result.get("issues") or [] if isinstance(item, dict)]

            host.log(f"Validation failed (attempt {attempt} of {MAX_JSON_ATTEMPTS}): {len(issues)} problem(s)")
            last = attempt == MAX_JSON_ATTEMPTS
            if self.mode == "human":
                action = await host.json_failed(attempt, issues, reply, self.mode)
                self._check()
                if action != "retry" or last:
                    raise SkipJob("invalid_json", f"{len(issues)} problem(s) after {attempt} attempt(s)")
            elif last:
                raise SkipJob("invalid_json", f"{len(issues)} problem(s) after {attempt} attempts")

            # Ask for a corrected reply in the SAME conversation.
            host.set_step(2, f"Asking ChatGPT to correct the JSON (attempt {attempt + 1} of {MAX_JSON_ATTEMPTS})…")
            self.host.browser.show_tab(tab)
            try:
                reply = await self._pausable_run(self._exchange(compose_retry_message(issues)))
            except TakenOver:
                reply, tab = await self._take_over_chat(self._chat_tab or tab)
                self._chat_tab = tab
            else:
                tab = self._chat_tab or tab  # a fresh chat may have replaced it

        raise SkipJob("invalid_json")

    async def _conversation_url(self, tab: BrowserTab) -> str | None:
        """The canonical https://chatgpt.com/c/<id> link, once the tab's address becomes one."""
        for _ in range(25):
            url = chatgpt.conversation_url(tab.page())
            if url:
                return url[: self.ctx.limits["chatUrlMax"]]
            if self.cancel.is_set():
                break
            await asyncio.sleep(0.2)
        return None


@dataclass
class _Facts:
    """What the Groq check is told about the page."""

    data: ReviewData
    title: str
    form_field_count: int = 0
    has_jobposting_ldjson: bool = False

    @property
    def url(self) -> str:
        return self.data.jd_url

    @property
    def role(self) -> str:
        return self.data.role

    @property
    def company(self) -> str:
        return self.data.company

    @property
    def jd_text(self) -> str:
        return self.data.jd_text
