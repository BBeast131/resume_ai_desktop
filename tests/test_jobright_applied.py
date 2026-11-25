"""JobRight: a saved job is marked "Already Applied" on JobRight (its "..." menu)."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from PySide6.QtWidgets import QWidget

from app.automation.capture import CaptureResult
from app.automation.jobright_applied import has_card, jobright_job_id, mark_applied
from app.browser.jsbridge import run_js_json
from app.ui.pages import job_search as job_search_module
from app.ui.pages.job_search import TOAST_NOT_MARKED, JobSearchPage
from app.ui.widgets.common import ToastHost
from tests.fake_api import FakeApi, make_context
from tests.helpers import FIXTURES, load_html

LIST_URL = "https://jobright.ai/jobs/recommend"
JOB = "6ac9c7e3ab9efaee043a01f5"
OTHER = "6ade7bbec5c64fa3d9cb81f3"
LIST = (FIXTURES / "pages" / "jobright_list.html").read_text(encoding="utf-8")


def detail_page(job_id: str = JOB) -> str:
    """The job's own page: a header "..." menu, and a "similar jobs" card for another job."""
    return LIST.replace(
        '<div class="index_jobs-list-scrollable__oMkUx">',
        """
        <header><h1>Full Stack Java Engineer</h1>
          <div class="ant-space-compact ant-dropdown-button">
            <button class="ant-btn ant-dropdown-trigger" data-menu="header" type="button">...</button>
          </div></header>
        <section class="similar"><div class="index_jobs-list-scrollable__oMkUx">""",
    ).replace(f'<div id="{job_id}" class="job-card-flag-classname', '<div id="removed" class="gone')


async def picked(page) -> list[str]:
    return await run_js_json(page, "window.__picked")


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        (f"https://jobright.ai/jobs/info/{JOB}", JOB),
        (f"https://jobright.ai/jobs/info/{JOB}?utm_source=1", JOB),
        (f"https://www.jobright.ai/jobs/info/{JOB}/", JOB),
        ("https://jobright.ai/jobs/recommend", None),
        (f"https://boards.greenhouse.io/acme/jobs/{JOB}", None),
        ("https://jobright.ai.evil.example/jobs/info/6ac9c7e3ab9e", None),
    ],
)
def test_job_id_comes_only_from_a_jobright_job_page(url, expected):
    assert jobright_job_id(url) == expected


async def test_on_the_list_only_that_jobs_already_applied_is_chosen(web_page):
    await load_html(web_page, LIST, LIST_URL)
    assert await has_card(web_page, JOB) and not await has_card(web_page, "0123456789ab")

    result = await mark_applied(web_page, JOB)

    assert result.marked and result.where == "list" and result.gone
    assert await picked(web_page) == [f"applied:{JOB}"]  # not Remove, not Not Interested
    assert await run_js_json(web_page, f"!document.getElementById('{JOB}')")
    assert await run_js_json(web_page, f"!!document.getElementById('{OTHER}')")  # the other job stays
    assert await run_js_json(web_page, "window.__applyNow === undefined")  # Apply is never touched
    assert await run_js_json(
        web_page, "document.querySelectorAll('.ant-dropdown:not(.ant-dropdown-hidden)').length"
    ) in (0, 1)


async def test_a_confirmation_is_answered_yes(web_page):
    await load_html(web_page, LIST, LIST_URL)
    await run_js_json(web_page, "(window.__confirm = true)")
    result = await mark_applied(web_page, JOB)
    assert result.marked and result.gone
    assert await run_js_json(web_page, "window.__confirmed === true")


async def test_on_the_jobs_own_page_the_header_menu_is_used(web_page):
    await load_html(web_page, detail_page(), f"https://jobright.ai/jobs/info/{JOB}")
    result = await mark_applied(web_page, JOB)
    assert result.marked and result.where == "page"
    assert await picked(web_page) == ["applied:page"]  # never the similar job's card


async def test_nothing_is_clicked_on_a_page_without_the_job(web_page):
    await load_html(web_page, LIST, LIST_URL)
    result = await mark_applied(web_page, "0123456789abcdef01234567")
    assert result.status == "no_card" and not result.marked
    assert await picked(web_page) == []


# ---------------------------------------------------------------------------
# Job Search
# ---------------------------------------------------------------------------


@pytest.fixture
def search(tmp_path: Path, qtbot, web_profile):
    ctx = make_context(tmp_path, api=FakeApi())
    ctx.web_profile = web_profile
    holder = QWidget()
    qtbot.addWidget(holder)
    toasts = ToastHost(holder)
    page = JobSearchPage(ctx, toasts, web_profile)
    page.setParent(holder)
    holder.resize(1100, 760)
    holder.show()
    page.resize(1100, 760)
    page.show()
    yield ctx, page, toasts
    if page.browser is not None:
        page.browser.close_all()


async def wait_for(test, tries: int = 120) -> bool:
    for _ in range(tries):
        if test():
            return True
        await asyncio.sleep(0.05)
    return bool(test())


async def test_auto_mode_marks_the_saved_job_on_the_list_it_came_from(search, monkeypatch):
    ctx, page, toasts = search
    answers = [CaptureResult("saved", "Saved: Engineer at Acme", "success", "job-1")]

    async def fake_capture(_page, _opener_url, _store, _api):
        return answers.pop(0)

    monkeypatch.setattr(job_search_module, "capture_job", fake_capture)
    assert page.mark_applied.isChecked()  # on by default
    listing = page.browser.add_tab(None)
    await load_html(listing.page(), LIST, LIST_URL)
    view = page.browser.add_tab(None, opener=listing)
    await load_html(view.page(), detail_page(), f"https://jobright.ai/jobs/info/{JOB}")

    assert await wait_for(lambda: len(page.marks) == 1)
    assert page.marks[0].marked and page.marks[0].where == "list"
    assert view not in page.browser.views() and page.browser.current() is listing
    assert await picked(listing.page()) == [f"applied:{JOB}"]


async def test_a_skipped_job_is_left_alone_on_jobright(search, monkeypatch):
    ctx, page, toasts = search

    async def fake_capture(_page, _opener_url, _store, _api):
        return CaptureResult("linkedin", "Skipped: LinkedIn job", "info")

    monkeypatch.setattr(job_search_module, "capture_job", fake_capture)
    listing = page.browser.add_tab(None)
    await load_html(listing.page(), LIST, LIST_URL)
    view = page.browser.add_tab(None, opener=listing)
    await load_html(view.page(), detail_page(), f"https://jobright.ai/jobs/info/{JOB}")
    assert await wait_for(lambda: len(page.results) == 1)
    await asyncio.sleep(0.3)
    assert page.marks == []
    assert await picked(listing.page()) == []


async def test_switched_off_nothing_is_marked(search, monkeypatch):
    ctx, page, toasts = search
    page.mark_applied.setChecked(False)
    assert ctx.settings.jobright_mark_applied is False

    async def fake_capture(_page, _opener_url, _store, _api):
        return CaptureResult("saved", "Saved: Engineer at Acme", "success", "job-1")

    monkeypatch.setattr(job_search_module, "capture_job", fake_capture)
    listing = page.browser.add_tab(None)
    await load_html(listing.page(), LIST, LIST_URL)
    view = page.browser.add_tab(None, opener=listing)
    await load_html(view.page(), detail_page(), f"https://jobright.ai/jobs/info/{JOB}")
    assert await wait_for(lambda: view not in page.browser.views())
    assert page.marks == []
    assert await picked(listing.page()) == []


async def test_manual_save_marks_it_on_the_jobs_own_page_when_no_list(search):
    ctx, page, toasts = search
    page.set_mode("manual")
    view = page.browser.add_tab(None)
    await load_html(view.page(), detail_page(), f"https://jobright.ai/jobs/info/{JOB}")
    from app.automation.manual_save import ManualDraft

    draft = ManualDraft(f"https://jobright.ai/jobs/info/{JOB}", "jobright", "Engineer", "Acme", "x " * 200)
    result = page._store(draft, draft.role, draft.company, draft.jd_text, view)
    assert result.saved
    assert await wait_for(lambda: len(page.marks) == 1)
    assert page.marks[0].marked and page.marks[0].where == "page"


async def test_a_job_that_cannot_be_marked_says_so(search):
    ctx, page, toasts = search
    page.set_mode("manual")
    view = page.browser.add_tab(None)
    await load_html(view.page(), "<html><body><h1>Engineer</h1></body></html>", f"https://jobright.ai/jobs/info/{JOB}")
    from app.automation.manual_save import ManualDraft

    draft = ManualDraft(f"https://jobright.ai/jobs/info/{JOB}", "jobright", "Engineer", "Acme", "x " * 200)
    page._store(draft, draft.role, draft.company, draft.jd_text, view)
    assert await wait_for(lambda: len(page.marks) == 1)
    assert not page.marks[0].marked
    assert ("info", TOAST_NOT_MARKED) in toasts.history
