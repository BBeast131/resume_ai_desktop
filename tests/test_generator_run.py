"""A whole run through the real screen: MainWindow + embedded browser + fixture pages."""

from __future__ import annotations

import asyncio

import pytest
from PySide6.QtCore import QUrl

from app.automation import chatgpt
from app.automation import pipeline as pipeline_module
from app.ui.main_window import MainWindow
from app.ui.styles import apply_theme
from tests.fake_api import make_context
from tests.helpers import FIXTURES

CHATGPT = QUrl.fromLocalFile(str(FIXTURES / "chatgpt" / "composer.html")).toString()
JOB = QUrl.fromLocalFile(str(FIXTURES / "pipeline" / "real_job.html")).toString()
LOGIN = QUrl.fromLocalFile(str(FIXTURES / "pipeline" / "login_wall.html")).toString()


@pytest.fixture
def window(tmp_path, qtbot, qapp, web_profile, monkeypatch):
    apply_theme(qapp)
    monkeypatch.setattr(chatgpt, "POLL_SECONDS", 0.2)
    monkeypatch.setattr(chatgpt, "STABLE_SECONDS", 0.4)
    monkeypatch.setattr(chatgpt, "COMPLETE_JSON_QUIET_SECONDS", 0.4)
    monkeypatch.setattr(pipeline_module, "WEB_SCHEMES", ("http://", "https://", "file://"))
    ctx = make_context(tmp_path)
    ctx.web_profile = web_profile
    ctx.settings.automation_seconds = 1
    ctx.store.set_prompt("You write resumes.\n{{PASTE_ORIGINAL_RESUME_HERE}}", "prompt.txt")
    window = MainWindow(ctx, chatgpt_url=CHATGPT)
    qtbot.addWidget(window)
    window.show()
    window.show_page("generator")
    yield window
    window.shutdown()
    window.generator.browser.close_all()
    window.job_search.browser.close_all()


def add(window, url: str, n: int = 1):
    job = window.ctx.store.add_saved_job(
        url=url, url_key=f"job-{n}", source_site="other", role="Engineer", company="Acme"
    ).job
    window.ctx.changed("jobs")
    return job


async def test_automation_run_from_start_to_summary(window):
    ctx, page = window.ctx, window.generator
    add(window, JOB)
    assert page.start.isEnabled() and page.start.text() == "Start"

    task = page.begin("automation")
    assert page.running and page.start.text() == "Stop"
    assert window.nav["generator"].running.isVisible()
    # The run keeps going while I look at another tab.
    window.show_page("dashboard")
    summary = await asyncio.wait_for(task, 120)

    assert summary.generated == 1 and not summary.stopped
    assert ctx.store.resume_count() == 1 and ctx.store.saved_job_count() == 0
    assert not page.running and page.start.text() == "Start"
    assert not window.nav["generator"].running.isVisible()
    # The browser stays on screen between runs; the run's step header goes away.
    assert page.board.currentWidget() is page.run_area and not page.stepper.isVisible()
    assert not page.browser.address.isReadOnly()
    assert page.download.isEnabled()  # the last resume of this run can be downloaded
    assert window.nav["generated"].badge.text() == "1"
    assert page.summary_dialog.generated.text() == "1 resume generated"
    page.summary_dialog.accept()
    # The log has steps and counts, never the job description.
    log = page.log_view.toPlainText()
    assert "[2/3]" in log and "Saved." in log and "Kubernetes" not in log
    # The resume is on its way to the web app.
    assert window._sync_debounce.isActive() or ctx.api.resumes


async def test_human_check_waits_for_next(window):
    ctx, page = window.ctx, window.generator
    add(window, JOB)
    task = page.begin("human")
    for _ in range(300):
        if page.alert_card.isVisible():
            break
        await asyncio.sleep(0.1)
    assert page.alert_title.text() == "Please check extracted JD and role, company name"
    assert page.review_panel.company.text() == "Acme Robotics"
    assert page.stepper.current == 1
    await asyncio.sleep(1.5)
    assert not task.done()  # it stays until I click

    page.review_panel.company.setText("Acme Robotics Inc.")
    page.review_panel.next_button.click()
    summary = await asyncio.wait_for(task, 120)
    assert summary.generated == 1
    assert ctx.store.list_resumes()[0].company == "Acme Robotics Inc."
    page.summary_dialog.accept()


async def test_stop_during_the_countdown(window):
    ctx, page = window.ctx, window.generator
    ctx.settings.automation_seconds = 30
    add(window, JOB)
    task = page.begin("automation")
    for _ in range(300):
        if page.countdown_card.isVisible():
            break
        await asyncio.sleep(0.1)
    assert page.countdown_title.text() == "Automation Running"
    page.start.click()  # the button is Stop now
    summary = await asyncio.wait_for(task, 30)
    assert summary.stopped and summary.generated == 0
    assert ctx.store.saved_job_count() == 1 and ctx.store.resume_count() == 0
    assert page.start.text() == "Start" and not page.countdown_card.isVisible()
    assert page.browser.views() == []
    page.summary_dialog.accept()


async def test_a_blocked_job_is_set_aside_and_shown_in_saved_jobs(window):
    ctx, page = window.ctx, window.generator
    object.__setattr__(ctx.config, "attention_grace_seconds", 1)
    add(window, LOGIN, 1)
    add(window, JOB, 2)
    summary = await asyncio.wait_for(page.begin("automation"), 180)
    assert summary.generated == 1 and len(summary.attention) == 1
    page.summary_dialog.accept()

    window.show_page("saved_jobs")
    table = window.saved_jobs.table
    assert table.rowCount() == 1
    badge = table.cellWidget(0, 4).findChild(type(window.user_name))
    assert badge.text() == "Needs attention: page needs sign-in"
    # The queue marks it too.
    window.show_page("generator")
    assert [item.state for item in page.queue_items.values()] == ["attention"]


async def test_job_search_captures_a_job_opened_in_a_new_tab(window, monkeypatch):
    import app.automation.capture as capture_module

    # The fixtures are local files; treat the opener as hiring.cafe.
    monkeypatch.setattr(capture_module, "site_of", lambda url: "hiring_cafe" if "listing" in url else "other")
    listing = FIXTURES / "pipeline" / "listing.html"
    listing.write_text(
        '<!doctype html><title>Jobs</title><a id="job" target="_blank" href="real_job.html">Senior Platform Engineer</a>',
        encoding="utf-8",
    )
    window.show_page("job_search")
    search = window.job_search
    tab = search.browser.add_tab(QUrl.fromLocalFile(str(listing)).toString())
    assert await tab.wait_loaded(20, settle=0.1)
    assert search.results == []  # a tab I opened myself is not a capture

    from app.browser.jsbridge import run_js

    await run_js(tab.page(), "document.getElementById('job').click()")
    for _ in range(200):
        if search.results:
            break
        await asyncio.sleep(0.1)
    assert search.results[-1].code == "saved"
    assert search.results[-1].toast == "Saved: Senior Platform Engineer at Acme Robotics"
    assert window.toasts.history[-1] == ("success", "Saved: Senior Platform Engineer at Acme Robotics")
    assert window.nav["saved_jobs"].badge.text() == "1"

    # Saved: the job's tab closes by itself and the list it came from is in front again.
    def job_tabs():
        return [view for view in search.browser.views() if view.current_url().endswith("real_job.html")]

    for _ in range(20):
        if not job_tabs():
            break
        await asyncio.sleep(0.05)
    assert job_tabs() == [] and tab in search.browser.views() and search.browser.current() is tab

    # The saved job shows up in the generator's queue.
    assert window.generator.queue_title.text() == "Job Queue (1)"


async def test_a_sign_in_popup_is_not_treated_as_a_job(window, monkeypatch):
    object.__setattr__(window.ctx.config, "login_hosts", ("accounts.example",))
    search = window.job_search
    window.show_page("job_search")

    class FakeTab:
        loading = False

        async def wait_loaded(self, timeout):
            return True

        def current_url(self):
            return "https://accounts.example/o/oauth2/auth"

    assert await search._capture(FakeTab(), "https://jobright.ai/") is None  # type: ignore[arg-type]
    assert search.results == [] and window.toasts.history == []


async def _until(condition, seconds: float = 60, what: str = "") -> None:
    for _ in range(int(seconds * 10)):
        if condition():
            return
        await asyncio.sleep(0.1)
    raise AssertionError(f"timed out: {what}")


def _card_button(page, text: str):
    return next(item for item in page.alert_card.buttons if item.text().strip().startswith(text))


async def test_the_browser_is_there_before_a_run_with_an_open_address_bar(window):
    page = window.generator
    assert page.board.currentWidget() is page.run_area and not page.stepper.isVisible()
    assert len(page.browser.views()) == 1  # ChatGPT, to check you are signed in
    assert not page.browser.address.isReadOnly() and page.browser.tabs.tabsClosable()


async def test_human_check_stop_step_lets_me_finish_chatgpt_and_shows_the_resume(window, monkeypatch):
    ctx, page = window.ctx, window.generator
    add(window, JOB)
    task = page.begin("human")
    assert page.start.text() == "Stop step" and page.stop_run.isVisible()

    await _until(lambda: page.alert_card.isVisible(), what="review")  # the review
    page.start.click()  # nothing automatic is running: the button says so and changes nothing
    assert page.toasts.history[-1][0] == "info" and not task.done()
    page.review_panel.next_button.click()

    await _until(
        lambda: (
            page.pipeline is not None
            and page.pipeline.can_take_over
            and page.status.text().startswith("Waiting for ChatGPT")
        ),
        what="chatgpt step",
    )
    page.start.click()  # Stop step: only the ChatGPT step stops
    await _until(
        lambda: page.alert_card.isVisible() and page.alert_title.text() == "Automatic ChatGPT step stopped",
        what="takeover card",
    )
    assert not task.done()
    await asyncio.sleep(1.5)  # I finish in ChatGPT
    _card_button(page, "Continue").click()

    await _until(
        lambda: page.alert_card.isVisible() and page.alert_title.text().startswith("Resume saved:"),
        what="resume card",
    )
    assert ctx.store.resume_count() == 1
    opened: list[str] = []
    page.open_resume.connect(opened.append)
    _card_button(page, "View resume").click()
    assert opened == [ctx.store.list_resumes()[0].id]
    window.show_page("generator")
    _card_button(page, "Next job").click()
    summary = await asyncio.wait_for(task, 60)
    assert summary.generated == 1 and not summary.stopped
    page.summary_dialog.accept()


async def test_generator_tabs_have_a_close_button_but_the_running_jobs_tabs_stay(window):
    from types import SimpleNamespace

    page = window.generator
    browser = page.browser
    assert browser.tabs.tabsClosable()
    busy = browser.add_tab(None)
    spare = browser.add_tab(None)
    page.pipeline = SimpleNamespace(busy_tabs={busy})  # a run working in `busy`
    try:
        browser.tabs.tabCloseRequested.emit(browser.tabs.indexOf(busy))
        assert busy in browser.views()
        assert page.toasts.history[-1][1].startswith("The run is working in this tab")
        browser.tabs.tabCloseRequested.emit(browser.tabs.indexOf(spare))
        assert spare not in browser.views()
    finally:
        page.pipeline = None
    browser.tabs.tabCloseRequested.emit(browser.tabs.indexOf(busy))
    assert busy not in browser.views()


async def test_automation_restarts_itself_after_a_chatgpt_outage_until_it_works(window, monkeypatch):
    from app.ui.pages import generator as generator_module

    ctx, page = window.ctx, window.generator
    add(window, JOB)
    monkeypatch.setattr(pipeline_module, "CHATGPT_FAILURES_BEFORE_PAUSE", 1)
    window.ctx.settings.chatgpt_attempts = 1
    monkeypatch.setattr(generator_module, "AUTO_RESTART_SECONDS", 1.0)
    real = chatgpt.wait_for_reply
    calls = {"n": 0}

    async def down_once(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            raise chatgpt.ReplyTimeout("ChatGPT did not finish in time.")
        return await real(*args, **kwargs)

    monkeypatch.setattr(chatgpt, "wait_for_reply", down_once)
    first = await asyncio.wait_for(page.begin("automation"), 120)

    # The run closed itself instead of waiting on an alert, and a restart is counting down.
    assert first.halted and first.generated == 0
    assert page.restart_pending and page.restart_attempt == 1 and not page.running
    assert not page.alert_card.isVisible()
    assert ctx.store.saved_job_count() == 1 and ctx.store.skipped_count() == 0  # the job is back in the queue

    # One second later (five minutes in the app) the run starts again on its own, and works.
    for _ in range(600):
        if ctx.store.resume_count() == 1 and not page.running:
            break
        await asyncio.sleep(0.2)
    assert ctx.store.resume_count() == 1 and not page.running
    assert not page.restart_pending and page.restart_attempt == 0
    assert page.summary_dialog.generated.text() == "1 resume generated"
    page.summary_dialog.accept()
    log = page.log_view.toPlainText()
    assert "Automatic restart 1" in log


async def test_dont_restart_calls_the_automatic_restart_off(window, monkeypatch):
    from app.ui.pages import generator as generator_module

    page = window.generator
    add(window, JOB)
    monkeypatch.setattr(pipeline_module, "CHATGPT_FAILURES_BEFORE_PAUSE", 1)
    window.ctx.settings.chatgpt_attempts = 1
    monkeypatch.setattr(generator_module, "AUTO_RESTART_SECONDS", 300)

    async def always_down(*args, **kwargs):
        raise chatgpt.ReplyTimeout("ChatGPT did not finish in time.")

    monkeypatch.setattr(chatgpt, "wait_for_reply", always_down)
    await asyncio.wait_for(page.begin("automation"), 120)
    assert page.restart_pending and page.countdown_card.isVisible()
    assert page.countdown_seconds.text() in ("5:00", "4:59")  # minutes, not 300s

    page.countdown_card.buttons[0].click()  # Don't restart
    assert not page.restart_pending and page.restart_attempt == 0 and not page.countdown_card.isVisible()
    await asyncio.sleep(0.3)
    assert not page.running


async def test_human_check_still_asks_instead_of_restarting(window, monkeypatch):
    page = window.generator
    add(window, JOB)
    monkeypatch.setattr(pipeline_module, "CHATGPT_FAILURES_BEFORE_PAUSE", 1)
    window.ctx.settings.chatgpt_attempts = 1

    async def always_down(*args, **kwargs):
        raise chatgpt.ReplyTimeout("ChatGPT did not finish in time.")

    monkeypatch.setattr(chatgpt, "wait_for_reply", always_down)
    task = page.begin("human")
    for _ in range(300):
        if page.alert_card.isVisible():
            break
        await asyncio.sleep(0.1)
    page.review_panel.next_button.click()  # the extracted job is fine
    for _ in range(600):
        if page.alert_card.isVisible() and "ChatGPT" in page.alert_title.text():
            break
        await asyncio.sleep(0.2)
    assert page.alert_title.text() == "ChatGPT has not answered 1 jobs in a row."  # it pauses and asks, as before
    page.alert_card.buttons[0].click()  # Stop run
    summary = await asyncio.wait_for(task, 60)
    assert summary.halted is None and not page.restart_pending
    page.summary_dialog.accept()


async def test_a_human_check_shows_an_alert_and_continue_now_carries_on(window, monkeypatch):
    ctx, page = window.ctx, window.generator
    add(window, JOB)
    monkeypatch.setattr(chatgpt, "CLEAR_SETTLE_SECONDS", 60.0)  # only the button resumes here
    real = chatgpt.submit_prompt
    calls = {"n": 0}

    async def check_once(page_, prompt, on_progress=None, cancel=None, pause_ms=20):
        calls["n"] += 1
        if calls["n"] == 1:
            raise chatgpt.ChatGPTBlocked("challenge")
        return await real(page_, prompt, on_progress=on_progress, cancel=cancel, pause_ms=pause_ms)

    monkeypatch.setattr(chatgpt, "submit_prompt", check_once)
    task = page.begin("automation")
    for _ in range(600):
        if page.alert_card.isVisible() and page.alert_title.text() == "ChatGPT needs you":
            break
        await asyncio.sleep(0.1)
    assert page.alert_title.text() == "ChatGPT needs you"
    assert "verify you are human" in page.alert_body.text()
    # The ChatGPT tab is the one in front, so the check can be done right away.
    assert "composer.html" in page.browser.current().url().toString()
    await asyncio.sleep(1.5)
    assert page.running and not task.done()  # no time limit, nothing skipped
    page.alert_card.buttons[1].click()  # Continue now
    summary = await asyncio.wait_for(task, 120)
    assert summary.generated == 1 and summary.skipped == [] and ctx.store.skipped_count() == 0
    page.summary_dialog.accept()
