"""Saved Jobs → Add job: a job typed in by hand (link optional)."""

from __future__ import annotations

from pathlib import Path

import pytest
from PySide6.QtWidgets import QLabel, QWidget

from app.automation.manual_save import (
    TOAST_ALREADY_GENERATED,
    TOAST_ALREADY_SAVED,
    TOAST_LOOKS_SAVED,
    save_typed_job,
    typed_job_lookalike,
    typed_job_problem,
)
from app.services.provider import LocalProvider
from app.sync.engine import public_job_payload, saved_job_payload, shareable
from app.ui.pages import saved_jobs as saved_jobs_module
from app.ui.pages.saved_jobs import AddJobDialog, SavedJobsPage
from app.ui.widgets.common import ToastHost
from tests.factories import add_resume, make_store
from tests.fake_api import make_context

JD = "We need a platform engineer to run our data pipelines and on-call rota. " * 2


@pytest.mark.parametrize(
    ("url", "role", "company", "jd", "problem"),
    [
        ("", "Engineer", "Acme", JD, None),
        ("https://careers.acme.test/1", "Engineer", "Acme", JD, None),
        ("", "", "Acme", JD, "Still needed: role"),
        ("", "Engineer", "", "short", "Still needed: company, a job description"),
        ("ftp://acme.test/1", "Engineer", "Acme", JD, "must start with http"),
        ("", "E" * 161, "Acme", JD, "160 characters"),
    ],
)
def test_the_form_says_what_is_missing(url, role, company, jd, problem):
    found = typed_job_problem(url, role, company, jd)
    assert (found is None) if problem is None else (problem in (found or ""))


def test_a_job_without_a_link_gets_a_private_key_and_is_never_shared(tmp_path: Path):
    store = make_store(tmp_path)
    result = save_typed_job(store, url="", role="Engineer", company="Acme", jd_text=JD)
    assert result.saved
    job = store.get_saved_job(result.job_id)
    assert job.source_site == "manual" and job.url == "" and job.url_key.startswith("manual:")
    assert not shareable(job)
    payload = saved_job_payload(job)
    assert payload["url"] is None and payload["urlKey"] == job.url_key and payload["sourceSite"] == "manual"
    # Two typed jobs without a link are two jobs.
    assert save_typed_job(store, url="", role="Engineer", company="Acme", jd_text=JD).saved


def test_a_job_with_a_link_is_checked_like_job_search(tmp_path: Path):
    store = make_store(tmp_path)
    link = "https://careers.acme.test/jobs/7"
    first = save_typed_job(store, url=link, role="Engineer", company="Acme", jd_text=JD)
    assert first.saved
    job = store.get_saved_job(first.job_id)
    assert shareable(job) and public_job_payload(job)["sourceSite"] == "other"
    assert save_typed_job(store, url=link, role="Engineer", company="Acme", jd_text=JD).toast == TOAST_ALREADY_SAVED
    add_resume(store, 9, url_key="careers.acme.test/jobs/8")
    again = save_typed_job(store, url="https://careers.acme.test/jobs/8", role="X", company="Y", jd_text=JD)
    assert again.toast == TOAST_ALREADY_GENERATED


def test_without_a_link_a_lookalike_is_flagged(tmp_path: Path):
    store = make_store(tmp_path)
    assert typed_job_lookalike(store, "Engineer", "Acme") is None
    save_typed_job(store, url="", role="Engineer", company="Acme", jd_text=JD)
    assert typed_job_lookalike(store, "engineer", "ACME") == TOAST_LOOKS_SAVED


@pytest.fixture
def page(tmp_path: Path, qtbot):
    ctx = make_context(tmp_path)
    holder = QWidget()
    qtbot.addWidget(holder)
    toasts = ToastHost(holder)
    view = SavedJobsPage(ctx, LocalProvider(ctx.store), toasts)
    view.setParent(holder)
    holder.resize(1200, 700)
    holder.show()
    return ctx, view, toasts


def test_add_job_from_the_saved_jobs_page(page, qtbot):
    ctx, view, toasts = page
    assert not view.add_job.isHidden()
    dialog = view.open_add_job()
    qtbot.addWidget(dialog)
    assert not dialog.confirm.isEnabled() and "Still needed" in dialog.hint.text()
    dialog.company.setText("Initech")
    dialog.role.setText("Data Engineer")
    dialog.jd.setPlainText(JD)
    assert dialog.confirm.isEnabled()
    dialog.confirm.click()

    assert toasts.history[-1][0] == "success"
    assert view.table.rowCount() == 1 and view.table.item(0, 1).text() == "Initech"
    assert view.table.item(0, 6).text() == "—"  # no link
    source = view.table.cellWidget(0, 3).findChild(QLabel, "Chip")
    assert source.text() == "Added by hand"
    assert ctx.store.saved_job_count() == 1


def test_a_lookalike_without_a_link_asks_first(page, monkeypatch):
    ctx, view, toasts = page
    view.add_typed_job("", "Engineer", "Acme", JD)
    answers: list[bool] = [False, True]
    monkeypatch.setattr(saved_jobs_module, "confirm", lambda *args, **kwargs: answers.pop(0))
    assert view.add_typed_job("", "Engineer", "Acme", JD) is None  # cancelled
    assert ctx.store.saved_job_count() == 1
    assert view.add_typed_job("", "Engineer", "Acme", JD).saved  # "Save anyway"
    assert ctx.store.saved_job_count() == 2


def test_the_dialog_is_plain(qtbot):
    holder = QWidget()
    qtbot.addWidget(holder)
    dialog = AddJobDialog(holder)
    dialog.url.setText("not a link")
    dialog.company.setText("Acme")
    dialog.role.setText("Engineer")
    dialog.jd.setPlainText(JD)
    assert not dialog.confirm.isEnabled() and "http" in dialog.hint.text()
    dialog.url.setText("")
    assert dialog.confirm.isEnabled()
