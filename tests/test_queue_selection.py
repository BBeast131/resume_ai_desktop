"""Resume Generating: pick jobs in the Job Queue; Human Check generates only those."""

from __future__ import annotations

import asyncio

import pytest
from PySide6.QtCore import QUrl

from app.automation import chatgpt
from app.automation import pipeline as pipeline_module
from app.automation.pipeline import Pipeline
from app.ui.main_window import MainWindow
from app.ui.pages.generator import StartDialog
from app.ui.styles import apply_theme
from tests.fake_api import make_context
from tests.helpers import FIXTURES

CHATGPT = QUrl.fromLocalFile(str(FIXTURES / "chatgpt" / "composer.html")).toString()
JOB = QUrl.fromLocalFile(str(FIXTURES / "pipeline" / "real_job.html")).toString()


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


def add(window, n: int, company: str):
    job = window.ctx.store.add_saved_job(
        url=f"{JOB}?n={n}", url_key=f"job-{n}", source_site="other", role="Engineer", company=company
    ).job
    window.ctx.changed("jobs")
    return job


def test_ticking_jobs_in_the_queue(window):
    page = window.generator
    first, second, third = add(window, 1, "Acme"), add(window, 2, "Beta"), add(window, 3, "Gamma")
    items = page.queue_items
    assert all(not item.check.isHidden() for item in items.values())
    assert page.selected == set() and page.selection_note.isHidden() and page.select_none.isHidden()

    items[third.id].check.setChecked(True)
    items[first.id].check.setChecked(True)
    # Queue order (oldest first), whatever order they were ticked in.
    assert page.selected_ids() == [first.id, third.id]
    assert page.selection_note.text() == "2 selected · Human Check generates only these."
    assert not page.select_none.isHidden()

    # The selection survives the queue being read again (a job saved meanwhile).
    add(window, 4, "Delta")
    assert page.selected_ids() == [first.id, third.id]
    assert page.queue_items[third.id].check.isChecked()

    page.set_selection(set())
    assert page.selected == set() and page.selection_note.isHidden()
    page.select_all.click()
    assert len(page.selected) == 4
    # A job that leaves the list leaves the selection.
    window.ctx.store.remove_saved_jobs([second.id])
    window.ctx.changed("jobs")
    assert second.id not in page.selected and len(page.selected) == 3


def test_the_start_dialog_offers_the_selection_only_for_human_check(window):
    page = window.generator
    dialog = StartDialog(page, "human", attention_count=1, seconds=3, skipped_count=1, selected_count=2)
    assert not dialog.only.isHidden() and dialog.only.text() == "Generate only the 2 selected jobs"
    assert dialog.only_selected
    assert not dialog.include.isEnabled() and not dialog.retry_skipped.isEnabled()
    dialog.only.setChecked(False)
    assert not dialog.only_selected and dialog.include.isEnabled()
    dialog.only.setChecked(True)
    dialog.select("automation")
    assert dialog.only.isHidden() and not dialog.only_selected
    assert "Automation runs the whole queue" in dialog.only_note.text()
    # Nothing ticked: the dialog is as before.
    plain = StartDialog(page, "human", attention_count=0, seconds=3)
    assert plain.only.isHidden() and not plain.only_selected and plain.only_note.isHidden()


def test_only_the_selected_jobs_are_in_a_limited_run_even_skipped_ones(window):
    ctx, page = window.ctx, window.generator
    first, second, third = add(window, 1, "Acme"), add(window, 2, "Beta"), add(window, 3, "Gamma")
    ctx.store.skip_saved_job(third.id, reason="no_jd", detail="", label="No job description")
    limited = Pipeline(ctx, page, "human", only_ids=[third.id, first.id])
    assert [job.id for job in limited.queue()] == [first.id, third.id]
    whole = Pipeline(ctx, page, "human")
    assert [job.id for job in whole.queue()] == [first.id, second.id]  # skipped stays out, as before


async def test_a_limited_run_shows_and_works_on_only_the_selected_job(window):
    ctx, page = window.ctx, window.generator
    first, second = add(window, 1, "Acme"), add(window, 2, "Beta")
    page.queue_items[second.id].check.setChecked(True)
    task = page.begin("automation", only_ids=page.selected_ids())
    assert set(page.queue_items) == {second.id}  # the queue shows what this run works on
    assert all(item.check.isHidden() for item in page.queue_items.values())
    assert page.selection_note.text() == "Generating only the 1 selected job."
    # A job saved during the run does not join it.
    add(window, 3, "Gamma")
    assert set(page.queue_items) == {second.id}
    summary = await asyncio.wait_for(task, 120)
    assert summary.generated == 1
    page.summary_dialog.accept()
    assert ctx.store.resume_count() == 1
    # Afterwards the whole queue is back, the generated job gone, nothing selected.
    remaining = set(page.queue_items)
    assert first.id in remaining and second.id not in remaining and page.selected == set()
