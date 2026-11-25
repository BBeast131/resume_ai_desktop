/*
 * Resume AI: keep ChatGPT writing while the app is not on screen.
 *
 * When the Resume AI window is minimized, covered, or on another Windows
 * virtual desktop (Ctrl+Win+Left/Right), Chromium stops drawing frames for it.
 * ChatGPT puts its streamed reply into the page from requestAnimationFrame
 * callbacks and pauses when the document says it is hidden, so the reply
 * stops growing and the app reads a cut-off answer.
 *
 * Installed by the embedded browser at document creation, in the page's own
 * world, on chatgpt.com only. It:
 *   - reports the document as visible and focused, and keeps
 *     "visibilitychange" from reaching the page;
 *   - runs every requestAnimationFrame callback within 100 ms even when no
 *     frame is drawn (a real frame still runs it first when there is one).
 *
 * Nothing is read or sent: it only changes timing.
 */
(function () {
  'use strict';
  var host = '';
  try {
    host = String(location.hostname || '').toLowerCase();
  } catch (e) {
    return;
  }
  if (!/(^|\.)(chatgpt\.com|chat\.openai\.com)$/.test(host)) return;
  if (window.__RAI_KEEPALIVE__) return;
  try {
    Object.defineProperty(window, '__RAI_KEEPALIVE__', { value: true, enumerable: false });
  } catch (e) {
    window.__RAI_KEEPALIVE__ = true;
  }

  // ---- always visible ----
  function define(target, name, getter) {
    try {
      Object.defineProperty(target, name, { configurable: true, get: getter });
    } catch (e) {
      /* ignore */
    }
  }
  define(Document.prototype, 'hidden', function () {
    return false;
  });
  define(Document.prototype, 'visibilityState', function () {
    return 'visible';
  });
  define(Document.prototype, 'webkitHidden', function () {
    return false;
  });
  define(Document.prototype, 'webkitVisibilityState', function () {
    return 'visible';
  });
  try {
    Document.prototype.hasFocus = function () {
      return true;
    };
  } catch (e) {
    /* ignore */
  }
  function swallow(event) {
    event.stopImmediatePropagation();
  }
  try {
    window.addEventListener('visibilitychange', swallow, true);
    document.addEventListener('visibilitychange', swallow, true);
    document.addEventListener('webkitvisibilitychange', swallow, true);
  } catch (e) {
    /* ignore */
  }

  // ---- animation frames that run without painting ----
  var realRequest = window.requestAnimationFrame;
  var realCancel = window.cancelAnimationFrame;
  if (typeof realRequest !== 'function' || typeof realCancel !== 'function') return;
  realRequest = realRequest.bind(window);
  realCancel = realCancel.bind(window);
  var FALLBACK_MS = 100;
  var nextId = 0;
  var pending = new Map();

  function requestFrame(callback) {
    if (typeof callback !== 'function') return realRequest(callback);
    var id = ++nextId;
    var entry = { done: false, frame: 0, timer: 0 };
    function run(timestamp) {
      if (entry.done) return;
      entry.done = true;
      pending.delete(id);
      realCancel(entry.frame);
      clearTimeout(entry.timer);
      callback(typeof timestamp === 'number' ? timestamp : performance.now());
    }
    entry.frame = realRequest(run);
    entry.timer = setTimeout(function () {
      run(performance.now());
    }, FALLBACK_MS);
    pending.set(id, entry);
    return id;
  }

  function cancelFrame(id) {
    var entry = pending.get(id);
    if (!entry) return;
    entry.done = true;
    pending.delete(id);
    realCancel(entry.frame);
    clearTimeout(entry.timer);
  }

  try {
    Object.defineProperty(requestFrame, 'name', { value: 'requestAnimationFrame' });
    Object.defineProperty(cancelFrame, 'name', { value: 'cancelAnimationFrame' });
  } catch (e) {
    /* ignore */
  }
  window.requestAnimationFrame = requestFrame;
  window.cancelAnimationFrame = cancelFrame;
})();
