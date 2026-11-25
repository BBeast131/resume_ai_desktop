"""JobRight: after a job is saved, mark it "Already Applied" on the user's JobRight account.

JobRight then hides the job from its lists, so the jobs still showing there are the
ones not saved yet. This is the same as the user opening the job's "..." menu and
choosing "Already Applied". It changes only the job's status on JobRight. It never
applies to the job and never opens or submits an application form.

Where it is done:
  * on the JobRight list the job was clicked from (the job's card has the job id as its
    element id): the card disappears at once, as when the user does it;
  * otherwise on the job's own page (jobright.ai/jobs/info/<id>), whose header menu has
    the same "Already Applied" item.

The script opens a "..." menu only inside that job's card (or, on the job's page, outside
any other job's card), and clicks only an item named "Already Applied" (JobRight's own
menu key ends in "-applied"). If JobRight asks to confirm, only a plain yes/confirm button
is pressed.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass
from urllib.parse import parse_qsl, urlsplit

from PySide6.QtWebEngineCore import QWebEnginePage

from app.automation.job_rules import is_jobright_detail_url
from app.browser.jsbridge import JsError, call_async_js, run_js_json

log = logging.getLogger(__name__)

_ID = re.compile(r"^[A-Za-z0-9_-]{6,64}$")

MARK_SCRIPT = r"""
(async function (jobId) {
  var sleep = function (ms) { return new Promise(function (r) { setTimeout(r, ms); }); };
  var YES = /^(yes|confirm|ok|okay|got it|done|i applied|yes,? i applied|already applied|mark as applied)$/i;
  var CLICK = ['pointerover', 'mouseover', 'pointerdown', 'mousedown', 'pointerup', 'mouseup', 'click'];
  function fire(el) {
    CLICK.forEach(function (type) {
      var Ctor = type.indexOf('pointer') === 0 && window.PointerEvent ? PointerEvent : MouseEvent;
      el.dispatchEvent(new Ctor(type, { bubbles: true, cancelable: true, view: window }));
    });
  }
  function visible(el) {
    if (!el || !el.isConnected) return false;
    var style = getComputedStyle(el);
    return style.display !== 'none' && style.visibility !== 'hidden';
  }
  function openMenus() {
    return Array.prototype.filter.call(document.querySelectorAll('.ant-dropdown'), function (menu) {
      return !menu.classList.contains('ant-dropdown-hidden') && visible(menu);
    });
  }
  function appliedItem() {
    var menus = openMenus();
    for (var m = 0; m < menus.length; m++) {
      var items = menus[m].querySelectorAll('[role="menuitem"], .ant-dropdown-menu-item');
      for (var i = 0; i < items.length; i++) {
        var key = items[i].getAttribute('data-menu-id') || '';
        var text = (items[i].innerText || items[i].textContent || '').replace(/\s+/g, ' ').trim();
        if (/-applied$/.test(key) || /^(already applied|mark(ed)? as applied)$/i.test(text)) return items[i];
      }
    }
    return null;
  }
  async function waitFor(test, ms) {
    var end = Date.now() + ms;
    while (Date.now() < end) {
      var value = test();
      if (value) return value;
      await sleep(80);
    }
    return test();
  }
  function closeMenus(trigger) {
    if (trigger && openMenus().length) fire(trigger);
    document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true }));
  }

  var path = location.pathname || '';
  var card = jobId ? document.getElementById(jobId) : null;
  if (card && !card.querySelector('a[href*="/jobs/info/' + jobId + '"]') && !/job-card/.test(String(card.className))) {
    card = null;  // an element with that id that is not a job card
  }
  var scope = null;
  var where = '';
  if (card) {
    scope = card;
    where = 'list';
  } else if (/^\/jobs?\/(info|detail|details|view)\//i.test(path) && (!jobId || path.indexOf(jobId) >= 0)) {
    scope = document;
    where = 'page';
  }
  if (!scope) return { status: 'no_card' };

  var triggers = Array.prototype.filter.call(
    scope.querySelectorAll('.ant-dropdown-trigger, [aria-label="more-options"]'),
    function (el) {
      if (where === 'page') {
        // Not another job's card ("similar jobs" lists on the job's page).
        var other = el.closest('.job-card-flag-classname, [class*="job-card"]');
        if (other && other.id && other.id !== jobId) return false;
      }
      return true;
    }
  );
  if (!triggers.length) return { status: 'no_menu', where: where };

  for (var t = 0; t < triggers.length; t++) {
    var trigger = triggers[t];
    if (trigger.tagName.toLowerCase() === 'svg' && trigger.closest('.ant-dropdown-trigger') !== trigger) {
      trigger = trigger.closest('.ant-dropdown-trigger') || trigger;
    }
    fire(trigger);
    var item = await waitFor(appliedItem, 1500);
    if (!item) {
      closeMenus(trigger);
      await sleep(150);
      continue;
    }
    var target = item.querySelector('.ant-dropdown-menu-title-content') || item;
    fire(target);
    // JobRight may ask to confirm: press only a plain yes / confirm.
    var confirm = await waitFor(function () {
      var boxes = document.querySelectorAll('.ant-modal-wrap, .ant-popover, .ant-popconfirm');
      for (var b = 0; b < boxes.length; b++) {
        if (!visible(boxes[b]) || boxes[b].classList.contains('ant-popover-hidden')) continue;
        var buttons = boxes[b].querySelectorAll('button');
        for (var k = 0; k < buttons.length; k++) {
          var label = (buttons[k].innerText || '').replace(/\s+/g, ' ').trim();
          if (YES.test(label)) {
            return buttons[k];
          }
        }
      }
      return null;
    }, 1200);
    if (confirm) fire(confirm);
    var left = function () { return !card.isConnected || !visible(card) || !document.getElementById(jobId); };
    var gone = where === 'list' ? await waitFor(left, 3000) : false;
    return { status: 'marked', where: where, confirmed: !!confirm, gone: !!gone };
  }
  return { status: 'no_item', where: where };
})
"""


@dataclass(frozen=True)
class MarkResult:
    #: marked | no_card | no_menu | no_item | failed
    status: str
    #: list (the card on the JobRight list) | page (the job's own page) | ""
    where: str = ""
    #: The card left the list afterwards (list only).
    gone: bool = False

    @property
    def marked(self) -> bool:
        return self.status == "marked"


def jobright_job_id(url: str) -> str | None:
    """The JobRight job id in a job page link (jobright.ai/jobs/info/<id>), or None."""
    if not is_jobright_detail_url(url):
        return None
    parts = urlsplit(url)
    for key, value in parse_qsl(parts.query):
        if key.lower() in ("jobid", "job_id") and _ID.match(value):
            return value
    segment = parts.path.rstrip("/").rsplit("/", 1)[-1]
    return segment if _ID.match(segment) else None


async def has_card(page: QWebEnginePage, job_id: str) -> bool:
    """Is this job's card on the JobRight list shown in `page`?"""
    expression = (
        "(function (id) { var card = document.getElementById(id);"
        " return !!(card && (card.querySelector('a[href*=\"/jobs/info/' + id + '\"]')"
        " || /job-card/.test(String(card.className)))); })(" + json.dumps(job_id) + ")"
    )
    try:
        return bool(await run_js_json(page, expression, timeout=5.0))
    except JsError:
        return False


async def mark_applied(page: QWebEnginePage, job_id: str, timeout: float = 15.0) -> MarkResult:
    """Choose "Already Applied" for this job in `page` (its card on a list, or its own page)."""
    if not _ID.match(job_id):
        return MarkResult("failed")
    try:
        value = await call_async_js(page, f"({MARK_SCRIPT})({json.dumps(job_id)})", timeout=timeout)
    except JsError as error:
        log.info("jobright.mark_applied failed=%s", type(error).__name__)
        return MarkResult("failed")
    if not isinstance(value, dict):
        return MarkResult("failed")
    result = MarkResult(str(value.get("status") or "failed"), str(value.get("where") or ""), bool(value.get("gone")))
    log.info("jobright.mark_applied status=%s where=%s gone=%s", result.status, result.where, result.gone)
    return result
