"""The generation pipeline, end to end against local fixture pages.

The job pages and the ChatGPT page are local HTML; the web app is a fake.
The screen is a scripted host, so each test decides what "the user" does.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest
from PySide6.QtCore import QUrl

from app.automation import chatgpt
from app.automation import pipeline as pipeline_module
from app.automation.pipeline import Pipeline, ReviewData, Stopped
from app.browser.browser import BrowserWidget
from app.data.models import SavedJob
from tests.factories import RESUME
from tests.fake_api import FakeApi, make_context
from tests.helpers import FIXTURES


def url(name: str) -> str:
    return QUrl.fromLocalFile(str(FIXTURES / "pipeline" / name)).toString()


CHATGPT = QUrl.fromLocalFile(str(FIXTURES / "chatgpt" / "composer.html")).toString()
LOGGED_OUT = QUrl.fromLocalFile(str(FIXTURES / "chatgpt" / "logged_out.html")).toString()


class Host:
    """A scripted screen."""

    def __init__(self, browser: BrowserWidget) -> None:
        self.browser = browser
        self.steps: list[tuple[int, str]] = []
        self.logs: list[str] = []
        self.marks: list[tuple[str, str]] = []
        self.reviews: list[ReviewData] = []
        self.blocked_calls: list[str] = []
        self.json_calls: list[tuple[int, int]] = []
        self.chat_blocked: list[str] = []
        self.person_calls: list[str] = []
        # Scripted answers
        self.on_review: Any = lambda data: data
        self.blocked_answers: list[str] = []
        self.json_answers: list[str] = []
        self.chat_answers: list[str] = []
        self.web_answers: list[str] = []
        self.takeovers: list[tuple[int, str]] = []
        self.ready: list[tuple[str, str]] = []

        async def keep_going(_step: int) -> str:
            return "continue"

        self.on_taken_over: Any = keep_going

        async def press_stop(_message: str) -> str:
            return "stop"

        # What "the user" does while ChatGPT needs a person. Default: press Stop run.
        self.on_person: Any = press_stop

    def set_step(self, step: int, status: str) -> None:
        self.steps.append((step, status))

    def log(self, text: str) -> None:
        self.logs.append(text)

    def mark(self, job_id: str, state: str) -> None:
        self.marks.append((job_id, state))

    async def review(self, job: SavedJob, data: ReviewData, mode: str) -> ReviewData | None:
        self.reviews.append(data)
        return self.on_review(data)

    async def blocked(self, job: SavedJob, message: str, mode: str) -> str:
        self.blocked_calls.append(message)
        # Automation with no one at the keyboard: the grace period ends in "skip".
        return self.blocked_answers.pop(0) if self.blocked_answers else "skip"

    async def chatgpt_blocked(self, message: str) -> str:
        self.chat_blocked.append(message)
        return self.chat_answers.pop(0) if self.chat_answers else "stop"

    async def person_needed(self, message: str) -> str:
        self.person_calls.append(message)
        return await self.on_person(message)

    async def json_failed(self, attempt: int, issues: list[dict[str, Any]], raw: str, mode: str) -> str:
        self.json_calls.append((attempt, len(issues)))
        return self.json_answers.pop(0) if self.json_answers else "skip"

    async def web_unreachable(self, message: str) -> str:
        return self.web_answers.pop(0) if self.web_answers else "stop"

    async def countdown(self, seconds: int, text: str) -> None:
        return None

    async def taken_over(self, step: int, title: str, text: str) -> str:
        self.takeovers.append((step, title))
        return await self.on_taken_over(step)

    async def resume_ready(self, resume_id: str, title: str) -> None:
        self.ready.append((resume_id, title))

    def states(self) -> list[str]:
        return [state for _job, state in self.marks if state != "current"]


@pytest.fixture
def rig(tmp_path: Path, qtbot, web_profile, monkeypatch):
    monkeypatch.setattr(chatgpt, "POLL_SECONDS", 0.2)
    monkeypatch.setattr(chatgpt, "STABLE_SECONDS", 0.4)
    monkeypatch.setattr(chatgpt, "COMPLETE_JSON_QUIET_SECONDS", 0.4)
    monkeypatch.setattr(chatgpt, "CHALLENGE_GRACE_SECONDS", 0.6)
    monkeypatch.setattr(chatgpt, "CLEAR_POLL_SECONDS", 0.2)
    monkeypatch.setattr(chatgpt, "CLEAR_SETTLE_SECONDS", 0.6)
    monkeypatch.setattr(chatgpt, "REPLY_ERROR_GRACE_SECONDS", 0.4)

    # The fixtures are local files: tell the pipeline which of them stand for jobright and LinkedIn.
    def site_of(address: str) -> str:
        if "jobright" in address:
            return "jobright"
        if "linkedin" in address:
            return "linkedin"
        return "other"

    monkeypatch.setattr(pipeline_module, "site_of", site_of)
    monkeypatch.setattr(pipeline_module, "WEB_SCHEMES", ("http://", "https://", "file://"))

    api = FakeApi()
    ctx = make_context(tmp_path, api=api)
    ctx.store.set_prompt("You write resumes.\n\n{{PASTE_ORIGINAL_RESUME_HERE}}", "prompt.txt")
    ctx.store.set_original_resume("Anthony Fox. Ten years of platform engineering.", "resume.txt")
    browser = BrowserWidget(web_profile)
    qtbot.addWidget(browser)
    browser.resize(900, 600)
    browser.show()  # a hidden page has its timers throttled to one per second
    host = Host(browser)

    def add(name: str, n: int = 1, **extra: Any) -> SavedJob:
        result = ctx.store.add_saved_job(
            url=url(name),
            url_key=f"{name}-{n}",
            source_site="other",
            role=extra.pop("role", "Engineer"),
            company=extra.pop("company", "Acme"),
            **extra,
        )
        return result.job

    def make(mode: str = "automation", **kwargs: Any) -> Pipeline:
        return Pipeline(ctx, host, mode, chatgpt_url=kwargs.pop("chatgpt_url", CHATGPT), **kwargs)  # type: ignore[arg-type]

    return ctx, api, host, add, make


async def test_a_job_becomes_a_validated_resume(rig):
    ctx, api, host, add, make = rig
    job = add("real_job.html")

    summary = await make().run()

    assert summary.generated == 1 and not summary.skipped and not summary.stopped
    resumes = ctx.store.list_resumes()
    assert len(resumes) == 1
    saved = resumes[0]
    assert (saved.role, saved.company) == ("Senior Platform Engineer", "Acme Robotics")
    assert saved.jd_url == url("real_job.html") and saved.apply_url is None
    assert "Kubernetes" in saved.jd_text
    # The NORMALISED resume the web app returned is what is stored.
    assert json.loads(saved.resume_json) == RESUME
    assert saved.candidate_name == "Anthony Fox"
    # The job left the saved list in the same transaction.
    assert ctx.store.saved_job_count() == 0 and ctx.store.get_saved_job(job.id).deleted_at is not None
    assert host.states() == ["done"]
    # Stepper went 1 → 2 → 3, and the tabs were closed afterwards.
    assert [step for step, _ in host.steps][0] == 1 and {1, 2, 3} <= {step for step, _ in host.steps}
    assert host.browser.views() == []
    # ChatGPT's reply went to the web app for validation exactly once.
    assert len(api.validate_calls) == 1 and '"ok"' in api.validate_calls[0]


async def test_the_whole_prompt_reaches_chatgpt(rig):
    ctx, api, host, add, make = rig
    add("real_job.html")
    await make().run()
    # The fixture echoes how many characters it received; it must be the whole composed message.
    received = json.loads(api.validate_calls[0])["received"]
    assert received > 1000
    assert any(text.startswith("Pasting prompt") or "Waiting for ChatGPT" in text for _step, text in host.steps)
    assert any(line.startswith("Prompt: ") for line in host.logs)
    # The log holds counts only: no job description, no resume text.
    assert not any("Kubernetes" in line or "platform engineering" in line for line in host.logs)


async def test_jobright_job_resolves_to_the_real_site(rig):
    ctx, api, host, add, make = rig
    add("jobright_job.html", jd_text="jobright snapshot " * 20)
    summary = await make().run()
    assert summary.generated == 1
    saved = ctx.store.list_resumes()[0]
    # The real site had a description: both URLs point to it.
    assert saved.jd_url == url("real_job.html") and saved.apply_url == url("real_job.html")
    assert saved.source_url == url("jobright_job.html")
    assert "shown on the job board" not in saved.jd_text


async def test_form_only_real_site_falls_back_to_the_jobright_description(rig):
    ctx, api, host, add, make = rig
    add("jobright_form.html")
    summary = await make().run()
    assert summary.generated == 1
    saved = ctx.store.list_resumes()[0]
    assert saved.jd_url == url("jobright_form.html") and saved.apply_url == url("form_job.html")
    assert "shown on the job board" in saved.jd_text


async def test_a_jobright_job_that_leads_to_linkedin_is_cancelled(rig):
    ctx, api, host, add, make = rig
    add("jobright_to_linkedin.html", 1)
    add("real_job.html", 2)
    summary = await make().run()
    assert summary.generated == 1
    assert [(record.reason) for record in summary.skipped] == ["linkedin"]
    assert host.states() == ["skipped", "done"]
    assert [skip.reason for skip in ctx.store.list_skips()] == ["linkedin"]
    # It stays in Saved Jobs, marked Skipped, and is left out of the next run.
    assert [job.skip_reason for job in ctx.store.list_saved_jobs()] == ["LinkedIn job"]
    assert ctx.store.queue(include_attention=False) == []


async def test_a_form_with_no_description_is_cancelled(rig):
    ctx, api, host, add, make = rig
    add("form_job.html")
    summary = await make().run()
    assert summary.generated == 0 and [record.reason for record in summary.skipped] == ["form_only_no_jd"]
    assert api.validate_calls == []  # never reached ChatGPT


async def test_a_blocked_job_is_set_aside_in_automation_and_the_queue_continues(rig):
    ctx, api, host, add, make = rig
    blocked = add("login_wall.html", 1)
    add("real_job.html", 2)

    summary = await make("automation").run()

    assert summary.generated == 1
    assert [record.reason for record in summary.attention] == ["needs_user_action"]
    assert host.blocked_calls == ["page needs sign-in"]
    assert host.states() == ["attention", "done"]
    # It stays in Saved Jobs, flagged, and is logged; it never reached ChatGPT.
    kept = ctx.store.list_saved_jobs()
    assert [job.id for job in kept] == [blocked.id] and kept[0].attention_reason == "page needs sign-in"
    assert [skip.reason for skip in ctx.store.list_skips()] == ["needs_user_action"]
    assert len(api.validate_calls) == 1

    # A later Automation run leaves it alone; one that includes such jobs, or Human Check, picks it up.
    assert make("automation").queue() == []
    assert [job.id for job in make("automation", include_attention=True).queue()] == [blocked.id]
    assert [job.id for job in make("human").queue()] == [blocked.id]


async def test_a_blocked_job_waits_for_the_user_in_human_check(rig):
    ctx, api, host, add, make = rig
    add("login_wall.html")

    async def user_signs_in_then_retries(job, message, mode):
        host.blocked_calls.append(message)
        assert mode == "human"
        # "Fix it in the browser on the left, then press Retry."
        tab = host.browser.views()[0]
        tab.load(QUrl(url("real_job.html")))
        await tab.wait_loaded(20, settle=0.2)
        return "retry"

    host.blocked = user_signs_in_then_retries  # type: ignore[method-assign]
    summary = await make("human").run()
    assert summary.generated == 1 and host.blocked_calls == ["page needs sign-in"]
    assert ctx.store.list_resumes()[0].company == "Acme Robotics"


async def test_cancel_job_in_review_removes_it_and_continues(rig):
    ctx, api, host, add, make = rig
    add("real_job.html", 1)
    add("real_job.html", 2)
    answers = [None, "keep"]
    host.on_review = lambda data: None if answers.pop(0) is None else data
    summary = await make("human").run()
    assert summary.generated == 1 and [record.reason for record in summary.skipped] == ["user_cancelled"]
    assert [job.skip_reason for job in ctx.store.list_saved_jobs()] == ["Cancelled by you"]
    assert [skip.reason for skip in ctx.store.list_skips()] == ["user_cancelled"]


async def test_edits_made_in_review_are_what_gets_saved(rig):
    ctx, api, host, add, make = rig
    add("real_job.html")

    def edit(data: ReviewData) -> ReviewData:
        data.company = "Acme Robotics Inc."
        data.role = "Platform Engineer"
        return data

    host.on_review = edit
    await make("human").run()
    saved = ctx.store.list_resumes()[0]
    assert (saved.company, saved.role) == ("Acme Robotics Inc.", "Platform Engineer")


async def test_review_shows_what_the_ai_check_corrected(rig):
    ctx, api, host, add, make = rig
    add("real_job.html")
    api.check_reply = {
        "role": "Platform Engineer",
        "company": "Acme Robotics",
        "isJobPosting": True,
        "hasJobDescription": True,
        "confidence": 0.4,
        "notes": "",
        "source": "groq",
        "roleCorrected": True,
        "companyCorrected": False,
    }
    await make().run()
    review = host.reviews[0]
    assert review.role == "Platform Engineer" and review.check.role_corrected and review.check.low_confidence
    # Only the first part of the description is sent for the check.
    assert len(api.check_calls[0]["jdText"]) <= 4000


async def test_incomplete_data_is_set_aside_in_automation(rig):
    ctx, api, host, add, make = rig
    add("real_job.html")

    def blank_company(data: ReviewData) -> ReviewData:
        data.company = ""
        return data

    host.on_review = blank_company
    summary = await make("automation").run()
    assert summary.generated == 0 and [record.detail for record in summary.attention] == ["Company is empty"]
    assert ctx.store.list_saved_jobs()[0].attention_reason == "Company is empty"
    assert api.validate_calls == []


async def test_invalid_json_is_retried_in_the_same_conversation(rig):
    ctx, api, host, add, make = rig
    add("real_job.html")
    bad = {"ok": False, "resume": None, "repaired": False, "issues": [{"path": "contact.email", "message": "Required"}]}
    api.validate_replies = [bad, {"ok": True, "resume": RESUME, "repaired": True, "issues": []}]

    summary = await make("automation").run()

    assert summary.generated == 1
    assert len(api.validate_calls) == 2
    # The second reply answers the correction request, which is far shorter than the prompt: same conversation.
    first, second = (json.loads(text)["received"] for text in api.validate_calls)
    assert second < first
    assert any("attempt 2 of 3" in text for _step, text in host.steps)


async def test_three_failed_attempts_skip_the_job(rig):
    ctx, api, host, add, make = rig
    add("real_job.html")
    api.validate_replies = [
        {"ok": False, "resume": None, "repaired": False, "issues": [{"path": "summary", "message": "Required"}]}
    ]

    summary = await make("automation").run()

    assert summary.generated == 0 and [record.reason for record in summary.skipped] == ["invalid_json"]
    assert len(api.validate_calls) == 3  # up to 3 attempts in total
    assert ctx.store.resume_count() == 0
    assert [skip.reason for skip in ctx.store.list_skips()] == ["invalid_json"]


async def test_human_check_decides_at_the_validation_modal(rig):
    ctx, api, host, add, make = rig
    add("real_job.html", 1)
    add("real_job.html", 2)
    bad = {"ok": False, "resume": None, "repaired": False, "issues": [{"path": "summary", "message": "Required"}]}
    api.validate_replies = [bad, {"ok": True, "resume": RESUME, "repaired": False, "issues": []}]
    host.json_answers = ["skip"]

    summary = await make("human").run()

    assert host.json_calls == [(1, 1)]
    assert [record.reason for record in summary.skipped] == ["invalid_json"] and summary.generated == 1


async def test_a_reply_without_json_is_never_checked(rig, monkeypatch):
    ctx, api, host, add, make = rig
    add("real_job.html")
    monkeypatch.setattr(chatgpt, "contains_json_object", lambda text: False)
    summary = await make("automation").run()
    assert api.validate_calls == [] and [record.reason for record in summary.skipped] == ["invalid_json"]


async def test_the_resume_is_checked_on_this_pc_even_with_the_web_app_down(rig):
    ctx, api, host, add, make = rig
    add("real_job.html")
    api.offline = True  # the web app (AI job check, downloads) is unreachable
    summary = await make().run()
    assert summary.generated == 1 and len(api.validate_calls) == 1


async def test_chatgpt_login_page_waits_for_you(rig):
    ctx, api, host, add, make = rig
    add("real_job.html", 1)
    add("real_job.html", 2)
    summary = await make("automation", chatgpt_url=LOGGED_OUT).run()
    assert summary.stopped and summary.generated == 0  # "the user" pressed Stop run
    assert host.person_calls == [pipeline_module.PERSON_MESSAGES["login"]] and host.chat_blocked == []
    # Nothing was skipped or lost: both jobs are still in the queue.
    assert ctx.store.saved_job_count() == 2 and ctx.store.list_skips() == []


async def test_stop_aborts_while_waiting_for_chatgpt_and_leaves_no_half_saved_record(rig, monkeypatch):
    ctx, api, host, add, make = rig
    add("real_job.html")
    run = make()

    async def never_finishes(page, baseline, timeout, on_progress=None, cancel=None, no_reply_seconds=None):
        on_progress and on_progress("Waiting for ChatGPT (0 reply blocks, 0 chars, Stop shown)")
        await cancel.wait()
        raise chatgpt.Cancelled()

    monkeypatch.setattr(chatgpt, "wait_for_reply", never_finishes)
    task = asyncio.ensure_future(run.run())
    for _ in range(200):
        if any("Waiting for ChatGPT" in text for _step, text in host.steps):
            break
        await asyncio.sleep(0.05)
    run.stop()
    summary = await asyncio.wait_for(task, 20)

    assert summary.stopped and summary.generated == 0
    assert ctx.store.resume_count() == 0 and ctx.store.saved_job_count() == 1
    assert host.browser.views() == []  # tabs closed
    with pytest.raises(Stopped):
        run._check()


async def test_a_chatgpt_timeout_reopens_chatgpt_and_sends_again(rig, monkeypatch):
    ctx, api, host, add, make = rig
    add("real_job.html", 1)
    add("real_job.html", 2)
    real = chatgpt.wait_for_reply
    calls = {"n": 0}

    async def first_times_out(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            raise chatgpt.ReplyTimeout("ChatGPT did not finish in time.")
        return await real(*args, **kwargs)

    monkeypatch.setattr(chatgpt, "wait_for_reply", first_times_out)
    summary = await make().run()
    assert summary.skipped == [] and summary.generated == 2
    assert any("reopening ChatGPT (attempt 2 of 3)" in line for line in host.logs)


async def test_chatgpt_failing_three_times_in_a_row_skips_the_job(rig, monkeypatch):
    ctx, api, host, add, make = rig
    add("real_job.html", 1)
    add("real_job.html", 2)
    opened: list[str] = []
    calls = {"n": 0}
    real = chatgpt.wait_for_reply

    async def first_job_never_answers(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] <= 3:
            raise chatgpt.ReplyStalled("no_reply", "ChatGPT did not start answering within 120 seconds")
        return await real(*args, **kwargs)

    monkeypatch.setattr(chatgpt, "wait_for_reply", first_job_never_answers)
    run = make()
    real_open = run._open

    def spy(address: str):
        opened.append(address)
        return real_open(address)

    monkeypatch.setattr(run, "_open", spy)
    summary = await run.run()
    assert [record.reason for record in summary.skipped] == ["chatgpt_failed"] and summary.generated == 1
    assert sum(1 for address in opened if address == CHATGPT) == 4  # 3 tries for job 1, 1 for job 2
    assert [line for line in host.logs if "reopening ChatGPT" in line] == [
        "ChatGPT did not start answering within 120 seconds; reopening ChatGPT (attempt 2 of 3)",
        "ChatGPT did not start answering within 120 seconds; reopening ChatGPT (attempt 3 of 3)",
    ]


def _chatgpt_pages(monkeypatch, run, pages: list[str]) -> None:
    """The ChatGPT tabs the run opens show these pages, in order (then the normal one)."""
    real_open = run._open

    def opener(address: str):
        if address == CHATGPT and pages:
            address = pages.pop(0)
        return real_open(address)

    monkeypatch.setattr(run, "_open", opener)


async def test_an_error_notice_from_chatgpt_reopens_a_fresh_chat(rig, monkeypatch):
    ctx, api, host, add, make = rig
    add("real_job.html")
    run = make()
    _chatgpt_pages(monkeypatch, run, [CHATGPT + "?reply=error"])
    summary = await run.run()
    assert summary.generated == 1 and summary.skipped == []
    assert any("ChatGPT showed an error instead of a reply; reopening ChatGPT" in line for line in host.logs)
    assert host.person_calls == [] and host.chat_blocked == []


async def test_no_reply_in_time_reopens_a_fresh_chat(rig, monkeypatch):
    ctx, api, host, add, make = rig
    add("real_job.html")
    ctx.settings.chatgpt_no_reply_seconds = 2
    run = make()
    _chatgpt_pages(monkeypatch, run, [CHATGPT + "?reply=silent"])
    summary = await run.run()
    assert summary.generated == 1 and summary.skipped == []
    assert any("did not start answering within 2 seconds; reopening ChatGPT" in line for line in host.logs)


async def test_chatgpt_timing_comes_from_settings(rig, monkeypatch):
    ctx, api, host, add, make = rig
    add("real_job.html")
    ctx.settings.chatgpt_open_seconds = 420
    ctx.settings.chatgpt_no_reply_seconds = 200
    ctx.settings.chatgpt_reply_timeout_seconds = 660
    ctx.settings.chatgpt_paste_pause_ms = 0
    seen: dict[str, list[float]] = {"composer": [], "pause": [], "no_reply": [], "reply": []}
    real_composer, real_submit, real_reply = chatgpt.wait_for_composer, chatgpt.submit_prompt, chatgpt.wait_for_reply

    async def composer(page, timeout=45.0, cancel=None):
        seen["composer"].append(timeout)
        return await real_composer(page, timeout=timeout, cancel=cancel)

    async def submit(page, prompt, on_progress=None, cancel=None, pause_ms=20):
        seen["pause"].append(pause_ms)
        return await real_submit(page, prompt, on_progress=on_progress, cancel=cancel, pause_ms=pause_ms)

    async def reply(page, baseline, timeout, on_progress=None, cancel=None, no_reply_seconds=None):
        seen["reply"].append(timeout)
        seen["no_reply"].append(no_reply_seconds)
        return await real_reply(page, baseline, timeout, on_progress, cancel, no_reply_seconds)

    monkeypatch.setattr(chatgpt, "wait_for_composer", composer)
    monkeypatch.setattr(chatgpt, "submit_prompt", submit)
    monkeypatch.setattr(chatgpt, "wait_for_reply", reply)
    summary = await make().run()
    assert summary.generated == 1
    # The open wait covers the page load AND the message box: what is left of 420 s.
    assert seen["composer"] and 400 < seen["composer"][0] <= 420
    assert seen["pause"][0] == 0 and seen["no_reply"][0] == 200 and seen["reply"][0] == 660


async def test_chatgpt_attempts_come_from_settings(rig, monkeypatch):
    ctx, api, host, add, make = rig
    add("real_job.html")
    ctx.settings.chatgpt_attempts = 2
    calls = {"n": 0}

    async def always_times_out(*args, **kwargs):
        calls["n"] += 1
        raise chatgpt.ReplyTimeout("ChatGPT did not finish in time.")

    monkeypatch.setattr(chatgpt, "wait_for_reply", always_times_out)
    summary = await make().run()
    assert calls["n"] == 2
    assert any("attempt 2 of 2" in line for line in host.logs)
    assert summary.generated == 0


async def test_a_human_check_over_the_chat_waits_and_carries_on_by_itself(rig, monkeypatch):
    ctx, api, host, add, make = rig
    add("real_job.html")

    async def nobody_presses_anything(_message: str) -> str:
        await asyncio.Event().wait()  # the alert just stays up
        return "stop"

    host.on_person = nobody_presses_anything
    # The check is up when the page loads and goes away 4 s later (the person solved it).
    summary = await make("automation", chatgpt_url=CHATGPT + "?check=4000", auto_restart=True).run()
    assert summary.generated == 1 and summary.skipped == [] and summary.halted is None
    assert host.person_calls == [pipeline_module.PERSON_MESSAGES["challenge"]]
    assert "ChatGPT is ready again; continuing." in host.logs


async def test_a_human_check_waits_with_no_time_limit_until_stop(rig):
    ctx, api, host, add, make = rig
    add("real_job.html")
    asked = asyncio.Event()

    async def wait_then_stop(_message: str) -> str:
        asked.set()
        await asyncio.sleep(3)  # far longer than any grace period: still waiting
        return "stop"

    host.on_person = wait_then_stop
    summary = await make("automation", chatgpt_url=CHATGPT + "?check=0", auto_restart=True).run()
    assert asked.is_set() and summary.stopped and summary.halted is None
    assert ctx.store.saved_job_count() == 1 and ctx.store.list_skips() == []  # nothing skipped


async def test_continue_now_resumes_after_a_human_check(rig, monkeypatch):
    ctx, api, host, add, make = rig
    add("real_job.html")
    real = chatgpt.submit_prompt
    calls = {"n": 0}

    async def check_once(page, prompt, on_progress=None, cancel=None, pause_ms=20):
        calls["n"] += 1
        if calls["n"] == 1:
            raise chatgpt.ChatGPTBlocked("challenge")
        return await real(page, prompt, on_progress=on_progress, cancel=cancel, pause_ms=pause_ms)

    async def press_continue(_message: str) -> str:
        return "continue"

    monkeypatch.setattr(chatgpt, "submit_prompt", check_once)
    host.on_person = press_continue
    summary = await make().run()
    assert summary.generated == 1 and calls["n"] == 2


async def test_the_usage_limit_closes_the_run_in_automation(rig, monkeypatch):
    ctx, api, host, add, make = rig
    add("real_job.html", 1)
    add("real_job.html", 2)
    summary = await make("automation", chatgpt_url=CHATGPT + "?reply=limit", auto_restart=True).run()
    assert summary.halted == "ChatGPT says its usage limit is reached."
    assert ctx.store.saved_job_count() == 2 and ctx.store.list_skips() == []


async def test_the_usage_limit_asks_in_human_check(rig):
    ctx, api, host, add, make = rig
    add("real_job.html")
    summary = await make("human", chatgpt_url=CHATGPT + "?reply=limit").run()
    assert host.chat_blocked == ["ChatGPT says its usage limit is reached."] and summary.stopped


async def test_jobs_run_oldest_first(rig):
    ctx, api, host, add, make = rig
    from tests.factories import utc

    newer = ctx.store.add_saved_job(
        url=url("real_job.html"), url_key="b", source_site="other", role="B", company="B", now=utc(2026, 10, 2)
    ).job
    older = ctx.store.add_saved_job(
        url=url("real_job.html"), url_key="a", source_site="other", role="A", company="A", now=utc(2026, 10, 1)
    ).job
    await make().run()
    assert [job_id for job_id, state in host.marks if state == "current"] == [older.id, newer.id]


async def test_a_chatgpt_login_page_in_the_middle_of_a_job_pauses_instead_of_skipping(rig, monkeypatch):
    ctx, api, host, add, make = rig
    add("real_job.html")
    real = chatgpt.submit_prompt
    calls = {"n": 0}

    async def blocked_once(page, prompt, on_progress=None, cancel=None, pause_ms=20):
        calls["n"] += 1
        if calls["n"] == 1:
            raise chatgpt.ChatGPTBlocked("login")
        return await real(page, prompt, on_progress=on_progress, cancel=cancel, pause_ms=pause_ms)

    monkeypatch.setattr(chatgpt, "submit_prompt", blocked_once)

    async def press_continue(_message: str) -> str:
        return "continue"

    host.on_person = press_continue
    summary = await make().run()
    assert host.person_calls == [pipeline_module.PERSON_MESSAGES["login"]] and host.chat_blocked == []
    assert summary.generated == 1 and not summary.skipped  # the job was not lost

    # ...and when the user stops instead, the job is still in the queue.
    add("real_job.html", 2)
    calls["n"] = 0
    host.on_person = Host(host.browser).on_person  # press Stop run
    summary = await make().run()
    assert summary.stopped and ctx.store.saved_job_count() == 1 and ctx.store.list_skips() == []


async def test_an_unexpected_error_in_one_job_keeps_it_saved_and_the_run_goes_on(rig, monkeypatch):
    ctx, api, host, add, make = rig
    add("real_job.html", 1)
    add("real_job.html", 2)
    real = pipeline_module.extract_page
    calls = {"n": 0}

    async def breaks_once(page, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("Internal C++ object already deleted: SECRET PAGE TEXT")
        return await real(page, **kwargs)

    monkeypatch.setattr(pipeline_module, "extract_page", breaks_once)
    summary = await make().run()
    assert summary.generated == 1 and len(summary.attention) == 1
    kept = ctx.store.list_saved_jobs()
    assert len(kept) == 1 and "unexpected problem" in kept[0].attention_reason
    assert "SECRET" not in str(host.logs) and "SECRET" not in kept[0].attention_reason


async def test_three_chatgpt_failures_in_a_row_pause_the_run(rig, monkeypatch):
    ctx, api, host, add, make = rig
    ctx.settings.chatgpt_attempts = 1
    for n in range(5):
        add("real_job.html", n)

    async def always_times_out(*args, **kwargs):
        raise chatgpt.ReplyTimeout("ChatGPT did not finish in time.")

    monkeypatch.setattr(chatgpt, "wait_for_reply", always_times_out)
    summary = await make().run()
    assert summary.stopped and len(summary.skipped) == 3
    assert host.chat_blocked == ["ChatGPT has not answered 3 jobs in a row."]
    assert len(ctx.store.queue(include_attention=False)) == 2  # an outage does not empty the queue
    assert ctx.store.skipped_count() == 3  # the three it skipped stay in Saved Jobs, marked Skipped


async def test_stop_during_the_last_wait_saves_nothing(rig, monkeypatch):
    ctx, api, host, add, make = rig
    add("real_job.html")
    run = make()

    async def stop_now(tab):
        run.stop()
        return None

    monkeypatch.setattr(run, "_conversation_url", stop_now)
    summary = await run.run()
    assert summary.stopped and ctx.store.resume_count() == 0 and ctx.store.saved_job_count() == 1


async def test_the_ai_check_can_rescue_a_page_that_looks_form_only(rig, monkeypatch):
    ctx, api, host, add, make = rig
    add("real_job.html", 1)
    real = pipeline_module.extract_page

    async def looks_like_a_form(page, **kwargs):
        extraction = await real(page, **kwargs)
        extraction.has_jobposting_ldjson = False
        extraction.prose_len = 300
        extraction.form_field_count = 6
        assert extraction.form_only and not extraction.has_jd
        return extraction

    monkeypatch.setattr(pipeline_module, "extract_page", looks_like_a_form)
    summary = await make().run()
    assert summary.generated == 1  # the check said: this is a real job description

    add("real_job.html", 2)
    api.check_reply = {
        "role": "Engineer",
        "company": "Acme",
        "isJobPosting": True,
        "hasJobDescription": False,
        "confidence": 0.9,
        "notes": "",
        "source": "groq",
        "roleCorrected": False,
        "companyCorrected": False,
    }
    summary = await make().run()
    assert [record.reason for record in summary.skipped] == ["form_only_no_jd"]


async def test_automation_shows_a_countdown_before_every_step_transition(rig):
    ctx, api, host, add, make = rig
    add("real_job.html", 1)
    add("real_job.html", 2)
    seen: list[str] = []

    async def countdown(seconds, text):
        seen.append(text)

    host.countdown = countdown  # type: ignore[method-assign]
    await make("automation").run()
    # Per job: before validating (② → ③); and once between the two jobs. (① → ② is the review countdown.)
    assert seen == ["Continuing in {n} seconds…"] * 3

    seen.clear()
    add("real_job.html", 3)
    await make("human").run()
    assert seen == []  # Human Check never counts down


async def test_apply_is_only_ever_clicked_on_jobright(rig, monkeypatch):
    ctx, api, host, add, make = rig
    add("jobright_job.html")
    clicks: list[str] = []
    real = pipeline_module.click_apply_control

    async def spy(page):
        clicks.append(page.url().toString())
        return await real(page)

    monkeypatch.setattr(pipeline_module, "click_apply_control", spy)
    # The saved URL no longer counts as a jobright page: nothing may be clicked there.
    monkeypatch.setattr(pipeline_module, "site_of", lambda address: "other")
    await make().run()
    assert clicks == []


# ---------------------------------------------------------------------------
# Several sources: the ATS API, and when the AI check may overrule them
# ---------------------------------------------------------------------------

ATS_JD = (
    "About Acme Robotics\nWe build warehouse robots.\n\nResponsibilities\n• Run Kubernetes clusters\n"
    "• Own the deployment pipeline\n\nRequirements\n• 6+ years of platform engineering\n• Go or Python\n"
) * 16


def _ats_posting(monkeypatch, company: str = "Acme Robotics, Inc.") -> list[list[str]]:
    from app.automation import ats_api
    from app.automation.ats_api import AtsPosting, AtsRef

    asked: list[list[str]] = []

    async def lookup(urls, http=None):
        asked.append(list(urls))
        return AtsPosting(
            "greenhouse", "Senior Platform Engineer", company, True, ATS_JD, "https://boards.greenhouse.io/acme/jobs/1"
        )

    monkeypatch.setattr(ats_api, "candidate_refs", lambda urls: [AtsRef("greenhouse", "u", "a")])
    monkeypatch.setattr(ats_api, "lookup", lookup)
    return asked


async def test_the_ats_api_copy_is_used_and_strong_sources_stand_against_the_ai_check(rig, monkeypatch):
    ctx, api, host, add, make = rig
    asked = _ats_posting(monkeypatch)
    api.check_reply = {
        "role": "Totally Different Role",
        "company": "Wrong Company",
        "isJobPosting": True,
        "hasJobDescription": True,
        "confidence": 0.95,
        "roleCorrected": True,
        "companyCorrected": True,
        "source": "groq",
    }
    add("real_job.html", role="Senior Platform Engineer", company="Acme Robotics")

    summary = await make().run()

    assert summary.generated == 1 and asked
    saved = ctx.store.list_resumes()[0]
    assert (saved.role, saved.company) == ("Senior Platform Engineer", "Acme Robotics")  # "Inc." tidied away
    assert saved.jd_text == ATS_JD.strip()
    assert any(line.startswith("Read the posting from greenhouse") for line in host.logs)
    assert any(line.startswith("Kept the role from") for line in host.logs)
    assert any(line.startswith("Kept the company from") for line in host.logs)
    sources = [line for line in host.logs if line.startswith("Sources: ")]
    assert sources and "description: ats" in sources[-1]
    # The log names sources and lengths, never the text.
    assert not any("warehouse robots" in line for line in host.logs)


async def test_the_ai_check_still_corrects_a_weakly_supported_role(rig):
    ctx, api, host, add, make = rig
    api.check_reply = {
        "role": "Platform Engineer (Corrected)",
        "company": "Acme Robotics",
        "isJobPosting": True,
        "hasJobDescription": True,
        "confidence": 0.9,
        "roleCorrected": True,
        "companyCorrected": False,
        "source": "groq",
    }
    # The listing and the page disagree on the role: no strong decision, so the check may correct it.
    add("real_job.html", role="Office Manager", company="Acme Robotics")
    summary = await make().run()
    assert summary.generated == 1
    assert ctx.store.list_resumes()[0].role == "Platform Engineer (Corrected)"


async def test_a_page_without_a_description_is_rescued_by_the_ats_api(rig, monkeypatch):
    ctx, api, host, add, make = rig
    _ats_posting(monkeypatch)
    add("form_job.html", role="Senior Platform Engineer", company="Acme Robotics")
    summary = await make().run()
    assert summary.generated == 1 and not summary.skipped
    assert ctx.store.list_resumes()[0].jd_text == ATS_JD.strip()


async def test_a_jobright_job_without_an_apply_button_keeps_the_original_posting_as_apply_url(rig):
    ctx, api, host, add, make = rig
    add("jobright_noapply.html")
    summary = await make().run()
    assert summary.generated == 1
    saved = ctx.store.list_resumes()[0]
    assert saved.jd_url == url("jobright_noapply.html")
    # The extension opens this, so the application is tracked on the site where it is filed.
    assert saved.apply_url == "https://careers.acme-robotics.test/jobs/77"
    assert any(line.startswith("No Apply button found") for line in host.logs)


async def test_jobright_apply_is_pressed_before_any_ats_lookup(rig, monkeypatch):
    ctx, api, host, add, make = rig
    from app.automation import extractor as extractor_module

    order: list[str] = []
    original_click = pipeline_module.click_apply_control

    async def click(page):
        order.append("click")
        return await original_click(page)

    async def lookup(urls, http=None):
        order.append("ats")
        return None

    from app.automation import ats_api

    monkeypatch.setattr(pipeline_module, "click_apply_control", click)
    monkeypatch.setattr(ats_api, "candidate_refs", lambda urls: ["ref"])
    monkeypatch.setattr(ats_api, "lookup", lookup)
    assert extractor_module  # the real page reader runs
    add("jobright_job.html")
    summary = await make().run()
    assert summary.generated == 1
    assert order[0] == "click" and "ats" in order
    saved = ctx.store.list_resumes()[0]
    assert saved.apply_url == url("real_job.html")


async def test_a_job_saved_by_hand_with_its_description_uses_it_when_the_page_shows_none(rig):
    ctx, api, host, add, make = rig
    saved_jd = (
        "About the role: build the platform. Responsibilities: own services end to end. "
        "Requirements: five years of experience with Python and cloud infrastructure. "
    ) * 3
    add("form_job.html", role="Platform Engineer", company="Acme Robotics", jd_text=saved_jd)
    summary = await make().run()
    assert summary.generated == 1 and not summary.skipped
    assert ctx.store.list_resumes()[0].jd_text == saved_jd.strip()
    assert "Using the job description saved with this job." in host.logs


async def test_one_sync_at_the_start_and_a_claim_before_each_job(rig):
    ctx, api, host, add, make = rig
    first = add("real_job.html", 1)
    done_elsewhere = add("real_job.html", 2)
    busy_elsewhere = add("real_job.html", 3)
    syncs: list[int] = []
    claims: list[str] = []

    async def before_run() -> None:
        syncs.append(1)

    async def claim(url_key: str) -> str:
        claims.append(url_key)
        if url_key == done_elsewhere.url_key:
            return "removed"  # generated on the other PC already
        if url_key == busy_elsewhere.url_key:
            return "claimed"  # the other PC is on it right now
        return "ok"

    pipeline = make()
    pipeline.before_run = before_run
    pipeline.claim = claim
    summary = await pipeline.run()
    assert syncs == [1]  # once, not per job
    assert claims == [first.url_key, done_elsewhere.url_key, busy_elsewhere.url_key]
    assert summary.generated == 1 and ctx.store.list_resumes()[0].url_key == first.url_key
    assert ctx.store.get_saved_job(done_elsewhere.id).deleted_at is not None  # left this PC's list
    busy = ctx.store.get_saved_job(busy_elsewhere.id)
    assert busy.deleted_at is None and busy.skip_reason is None  # still queued for later
    assert (done_elsewhere.id, "skipped") in host.marks and (busy_elsewhere.id, "skipped") in host.marks


async def test_a_failing_sync_or_claim_does_not_stop_the_run(rig):
    ctx, api, host, add, make = rig
    add("real_job.html")

    async def broken() -> None:
        raise RuntimeError("offline")

    async def broken_claim(_key: str) -> str:
        raise RuntimeError("offline")

    pipeline = make()
    pipeline.before_run = broken
    pipeline.claim = broken_claim
    summary = await pipeline.run()
    assert summary.generated == 1


# ---------------------------------------------------------------------------
# Skipped jobs stay in Saved Jobs; Human Check "Stop step"
# ---------------------------------------------------------------------------


async def test_a_skipped_job_stays_in_saved_jobs_marked_skipped_and_is_left_out_next_time(rig):
    ctx, api, host, add, make = rig
    job = add("form_job.html")
    summary = await make().run()
    assert [record.reason for record in summary.skipped] == ["form_only_no_jd"]
    kept = ctx.store.get_saved_job(job.id)
    assert kept.deleted_at is None and kept.skip_reason == "Application form with no job description"
    assert ctx.store.saved_job_count() == 1 and ctx.store.skipped_count() == 1
    assert ctx.store.list_skips()[0].reason == "form_only_no_jd"  # still in the skipped log

    # The next run leaves it out, unless asked to retry skipped jobs.
    again = await make().run()
    assert again.generated == 0 and not again.skipped
    retry = await make(include_skipped=True).run()
    assert [record.reason for record in retry.skipped] == ["form_only_no_jd"]


async def _take_over_when(host: Host, pipeline: Pipeline, ready: Any) -> None:
    for _ in range(600):
        if pipeline.can_take_over and ready():
            assert pipeline.take_over()
            return
        await asyncio.sleep(0.05)
    raise AssertionError("the step never became pausable")


async def test_stop_step_in_chatgpt_lets_me_finish_and_then_shows_the_resume(rig):
    ctx, api, host, add, make = rig
    add("real_job.html")

    async def finish_by_hand(step: int) -> str:
        await asyncio.sleep(1.5)  # I look at ChatGPT; its reply is complete meanwhile
        return "continue"

    host.on_taken_over = finish_by_hand
    pipeline = make("human")
    assert not pipeline.can_take_over and not pipeline.take_over()  # nothing running yet
    waiting = lambda: any(status.startswith("Waiting for ChatGPT") for _step, status in host.steps)  # noqa: E731
    trigger = asyncio.ensure_future(_take_over_when(host, pipeline, waiting))
    summary = await pipeline.run()
    await trigger

    assert summary.generated == 1 and not summary.stopped and not summary.skipped
    assert host.takeovers == [(2, "Automatic ChatGPT step stopped")]
    assert len(host.ready) == 1 and host.ready[0][0] == summary.last_resume_id
    assert ctx.store.resume_count() == 1 and ctx.store.saved_job_count() == 0
    assert "Stopped the ChatGPT step: you finish it." in host.logs


async def test_stop_step_while_reading_the_job_reads_the_page_in_front(rig):
    ctx, api, host, add, make = rig
    add("real_job.html", role="", company="")
    pipeline = make("human")
    trigger = asyncio.ensure_future(_take_over_when(host, pipeline, lambda: bool(host.steps)))
    summary = await pipeline.run()
    await trigger

    assert host.takeovers[0] == (1, "Automatic reading stopped")
    assert summary.generated == 1 and len(host.ready) == 1
    review = host.reviews[0]
    assert review.company and review.role and len(review.jd_text) >= 100  # read from the page in front


async def test_skip_after_stop_step_keeps_the_job_marked_skipped(rig):
    ctx, api, host, add, make = rig
    job = add("real_job.html")

    async def skip(_step: int) -> str:
        return "skip"

    host.on_taken_over = skip
    pipeline = make("human")
    trigger = asyncio.ensure_future(_take_over_when(host, pipeline, lambda: bool(host.steps)))
    summary = await pipeline.run()
    await trigger
    assert [record.reason for record in summary.skipped] == ["user_cancelled"]
    assert ctx.store.get_saved_job(job.id).skip_reason == "Cancelled by you"
    assert ctx.store.resume_count() == 0 and not host.ready


async def test_stop_step_is_human_check_only(rig):
    ctx, api, host, add, make = rig
    add("real_job.html")
    pipeline = make("automation")
    results: list[bool] = []

    async def press() -> None:
        for _ in range(100):
            results.append(pipeline.take_over())
            await asyncio.sleep(0.05)

    presser = asyncio.ensure_future(press())
    summary = await pipeline.run()
    presser.cancel()
    assert summary.generated == 1 and not any(results) and not host.takeovers


# ---------------------------------------------------------------------------
# Saved Jobs → Add job: a job typed in by hand
# ---------------------------------------------------------------------------

TYPED_JD = "Typed in by hand: we need a platform engineer for our data team. " * 3


async def test_a_typed_job_without_a_link_is_generated_from_what_was_typed(rig):
    ctx, api, host, add, make = rig
    from app.automation.manual_save import save_typed_job

    result = save_typed_job(ctx.store, url="", role="Data Engineer", company="Initech", jd_text=TYPED_JD)
    assert result.saved
    summary = await make("human").run()
    assert summary.generated == 1
    reviewed = host.reviews[-1]
    assert (reviewed.company, reviewed.role, reviewed.jd_url) == ("Initech", "Data Engineer", "")
    assert reviewed.jd_text.strip() == TYPED_JD.strip()
    assert api.check_calls == []  # no page, no AI check: what you typed counts
    saved = ctx.store.list_resumes()[0]
    assert (saved.company, saved.role, saved.jd_url) == ("Initech", "Data Engineer", "")
    assert saved.url_key.startswith("manual:")


async def test_a_typed_job_with_a_link_keeps_what_was_typed(rig):
    ctx, api, host, add, make = rig
    # As save_typed_job stores it (the fixture page is a local file, so it is stored directly).
    result = ctx.store.add_saved_job(
        url=url("real_job.html"),
        url_key="typed-1",
        source_site="manual",
        role="Platform Lead",
        company="Acme Corp",
        jd_text=TYPED_JD,
    )
    assert result.saved
    summary = await make().run()
    assert summary.generated == 1
    saved = ctx.store.list_resumes()[0]
    # The page was opened (its link is kept), but the typed company, role and description win.
    assert (saved.company, saved.role) == ("Acme Corp", "Platform Lead") and saved.jd_url == url("real_job.html")
    assert saved.jd_text.strip() == TYPED_JD.strip()


async def test_automation_closes_the_run_on_a_chatgpt_outage_and_puts_the_jobs_back(rig, monkeypatch):
    ctx, api, host, add, make = rig
    ctx.settings.chatgpt_attempts = 1
    for n in range(5):
        add("real_job.html", n)

    async def always_times_out(*args, **kwargs):
        raise chatgpt.ReplyTimeout("ChatGPT did not finish in time.")

    monkeypatch.setattr(chatgpt, "wait_for_reply", always_times_out)
    summary = await make("automation", auto_restart=True).run()
    # No alert waits for anyone: the run closes itself, so the app can start it again later.
    assert host.chat_blocked == []
    assert summary.stopped and summary.halted == "ChatGPT has not answered 3 jobs in a row."
    # ChatGPT was the problem, not the jobs: all five are back in the queue, none marked Skipped.
    assert len(ctx.store.queue(include_attention=False)) == 5 and ctx.store.skipped_count() == 0
    assert summary.skipped == []
    assert [state for _job, state in host.marks if state == "pending"] == ["pending"] * 3
    assert host.browser.views() == []  # every tab of the run is closed


async def test_automation_waits_for_you_on_a_chatgpt_sign_in_page_instead_of_closing_the_run(rig):
    ctx, api, host, add, make = rig
    add("real_job.html", 1)
    add("real_job.html", 2)
    summary = await make("automation", chatgpt_url=LOGGED_OUT, auto_restart=True).run()
    # A new run would hit the same page, so the run waits for a person (here: Stop run).
    assert host.chat_blocked == [] and summary.halted is None and summary.stopped
    assert host.person_calls == [pipeline_module.PERSON_MESSAGES["login"]]
    assert ctx.store.saved_job_count() == 2 and ctx.store.list_skips() == []


async def test_stop_is_never_mistaken_for_an_outage(rig, monkeypatch):
    ctx, api, host, add, make = rig
    add("real_job.html")
    run = make("automation", auto_restart=True)

    async def stop_while_waiting(*args, **kwargs):
        run.stop()
        raise chatgpt.Cancelled()

    monkeypatch.setattr(chatgpt, "wait_for_reply", stop_while_waiting)
    summary = await run.run()
    assert summary.stopped and summary.halted is None
