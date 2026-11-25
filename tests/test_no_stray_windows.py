"""No widget may flash up as a window of its own when the data changes.

A widget without a parent that is made visible becomes a top-level window for a
moment, even if it is put into a layout right after. On Windows that showed as a
small blank box flickering on every save, sync or generated resume (once per job
in the queue). This drives the main pages through data changes and fails on any
setVisible(True)/show() of a parentless widget other than the main window.
"""

from __future__ import annotations

import asyncio
import traceback

from PySide6.QtWidgets import QWidget

from app.ui.main_window import MainWindow
from app.ui.styles import apply_theme
from tests.fake_api import make_context


async def test_data_changes_never_flash_a_stray_window(tmp_path, qtbot, qapp, web_profile, monkeypatch):
    apply_theme(qapp)
    ctx = make_context(tmp_path)
    ctx.web_profile = web_profile
    for n in range(5):
        ctx.store.add_saved_job(
            url=f"https://boards.greenhouse.io/acme/jobs/{n}",
            url_key=f"k{n}",
            source_site="other",
            role="Engineer",
            company="Acme",
        )
    window = MainWindow(ctx, chatgpt_url="about:blank")
    qtbot.addWidget(window)
    window.show()
    await asyncio.sleep(0.3)

    strays: list[str] = []
    set_visible, show = QWidget.setVisible, QWidget.show

    def watched_set_visible(self: QWidget, on: bool) -> None:
        if on and self.parent() is None and not isinstance(self, MainWindow):
            strays.append(f"{type(self).__name__}\n" + "".join(traceback.format_stack(limit=5)[:-1]))
        set_visible(self, on)

    def watched_show(self: QWidget) -> None:
        if self.parent() is None and not isinstance(self, MainWindow):
            strays.append(f"{type(self).__name__}\n" + "".join(traceback.format_stack(limit=5)[:-1]))
        show(self)

    monkeypatch.setattr(QWidget, "setVisible", watched_set_visible)
    monkeypatch.setattr(QWidget, "show", watched_show)
    ctx.store.add_saved_job(
        url="https://jobs.lever.co/beta/1", url_key="k-new", source_site="other", role="Designer", company="Beta"
    )
    for page in ("dashboard", "saved_jobs", "generated", "generator", "job_search"):
        window.show_page(page)
        for kind in ("jobs", "resumes", "sync", "settings"):
            ctx.changed(kind)
            await asyncio.sleep(0.05)
    monkeypatch.undo()
    window.shutdown()
    window.generator.browser.close_all()
    window.job_search.browser.close_all()
    assert strays == [], "\n".join(strays)
