"""The embedded browser's profile: one per app user, kept on disk.

Logins to jobright, hiring.cafe and ChatGPT live in this profile, so they
survive restarts. Nothing here ever touches the user's own Chrome.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

from PySide6.QtCore import QObject
from PySide6.QtWebEngineCore import (
    QWebEngineDownloadRequest,
    QWebEngineProfile,
    QWebEngineScript,
    QWebEngineSettings,
)

from app.config import app_data_dir, resource_path, user_data_dir

#: ChatGPT only writes its reply into the page while the page is painted; these
#: stop Chromium throttling a tab that is covered, minimized, on another virtual
#: desktop or in the background (see also js/keepalive.js).
CHROMIUM_FLAGS = (
    "--disable-renderer-backgrounding",
    "--disable-background-timer-throttling",
    "--disable-backgrounding-occluded-windows",
)
#: With "background tabs at full speed" off, only this one stays: hidden job-board tabs slow down
#: like in Chrome, and ChatGPT's tab keeps rendering through keepalive.js and BrowserTab.keep_active.
LEAN_FLAGS = ("--disable-backgrounding-occluded-windows",)

#: The browser's disk cache stops growing here (sign-ins and site data are kept apart and never trimmed).
HTTP_CACHE_MAX_BYTES = 256 * 1024 * 1024

#: App-wide browser choices, read before the window exists (Settings writes them).
BROWSER_FLAGS_FILE = "browser_flags.json"


def _flags_path() -> Path:
    return app_data_dir() / BROWSER_FLAGS_FILE


def background_full_speed() -> bool:
    """Every hidden tab runs at full speed (the long-standing default)."""
    try:
        data = json.loads(_flags_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return True
    return bool(data.get("backgroundFullSpeed", True)) if isinstance(data, dict) else True


def set_background_full_speed(value: bool) -> None:
    """Takes effect at the next start (Chromium reads its flags once)."""
    try:
        path = _flags_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"backgroundFullSpeed": bool(value)}), encoding="utf-8")
    except OSError:
        pass
#: Chromium features switched off for the same reason (merged into one --disable-features).
DISABLED_FEATURES = ("CalculateNativeWinOcclusion", "IntensiveWakeUpThrottling")


def apply_chromium_flags() -> None:
    """Must run before QApplication is created."""
    current = os.environ.get("QTWEBENGINE_CHROMIUM_FLAGS", "")
    parts = [part for part in current.split() if part]
    wanted = CHROMIUM_FLAGS if background_full_speed() else LEAN_FLAGS
    missing = [flag for flag in wanted if flag not in parts]
    # Chromium keeps only the last --disable-features, so add ours to an existing one.
    features: list[str] = []
    kept: list[str] = []
    for part in parts:
        if part.startswith("--disable-features="):
            features.extend(item for item in part.split("=", 1)[1].split(",") if item)
        else:
            kept.append(part)
    features.extend(item for item in DISABLED_FEATURES if item not in features)
    os.environ["QTWEBENGINE_CHROMIUM_FLAGS"] = " ".join(
        [*kept, *missing, "--disable-features=" + ",".join(features)]
    ).strip()


def chrome_user_agent(profile: QWebEngineProfile) -> str:
    """The engine's own user agent with the QtWebEngine token removed.

    The real Chromium version stays, so sites see an ordinary desktop Chrome
    rather than an embedded browser they may refuse.
    """
    parts = [part for part in profile.httpUserAgent().split(" ") if not part.startswith("QtWebEngine/")]
    return " ".join(parts)


def unique_path(folder: Path, name: str) -> Path:
    target = folder / name
    counter = 1
    while target.exists():
        counter += 1
        target = folder / f"{Path(name).stem} ({counter}){Path(name).suffix}"
    return target


def make_profile(user_id: str, parent: QObject, downloads_dir: Path | None = None) -> QWebEngineProfile:
    """A persistent profile under the user's data folder."""
    storage = user_data_dir(user_id) / "browser"
    storage.mkdir(parents=True, exist_ok=True)

    profile = QWebEngineProfile(f"resume-ai-{user_id[:8] or 'user'}", parent)
    profile.setPersistentStoragePath(str(storage / "storage"))
    profile.setCachePath(str(storage / "cache"))
    profile.setHttpCacheType(QWebEngineProfile.HttpCacheType.DiskHttpCache)
    profile.setHttpCacheMaximumSize(HTTP_CACHE_MAX_BYTES)
    profile.setPersistentCookiesPolicy(QWebEngineProfile.PersistentCookiesPolicy.ForcePersistentCookies)
    profile.setHttpUserAgent(chrome_user_agent(profile))
    profile.setHttpAcceptLanguage("en-US,en;q=0.9")
    if hasattr(profile, "setPersistentPermissionsPolicy"):
        # Never remember a permission: every request is answered (refused) by the app.
        profile.setPersistentPermissionsPolicy(QWebEngineProfile.PersistentPermissionsPolicy.AskEveryTime)

    settings = profile.settings()
    settings.setAttribute(QWebEngineSettings.WebAttribute.JavascriptCanOpenWindows, True)
    settings.setAttribute(QWebEngineSettings.WebAttribute.JavascriptCanAccessClipboard, False)
    settings.setAttribute(QWebEngineSettings.WebAttribute.JavascriptCanPaste, False)
    settings.setAttribute(QWebEngineSettings.WebAttribute.LocalStorageEnabled, True)
    settings.setAttribute(QWebEngineSettings.WebAttribute.ScrollAnimatorEnabled, True)
    settings.setAttribute(QWebEngineSettings.WebAttribute.PlaybackRequiresUserGesture, True)
    settings.setAttribute(QWebEngineSettings.WebAttribute.FullScreenSupportEnabled, False)

    def on_download(request: QWebEngineDownloadRequest) -> None:
        folder = downloads_dir or Path.home() / "Downloads"
        folder.mkdir(parents=True, exist_ok=True)
        target = unique_path(folder, request.downloadFileName() or "download")
        request.setDownloadDirectory(str(target.parent))
        request.setDownloadFileName(target.name)
        request.accept()

    profile.downloadRequested.connect(on_download)
    install_network_capture(profile)
    install_keepalive(profile)
    return profile


KEEPALIVE_NAME = "resume-ai-keepalive"


def install_keepalive(profile: QWebEngineProfile) -> None:
    """Keep ChatGPT writing its reply while the window is minimized, covered or on another
    virtual desktop (see js/keepalive.js). Runs before ChatGPT's own scripts, top frame only."""
    scripts = profile.scripts()
    for existing in scripts.find(KEEPALIVE_NAME):
        scripts.remove(existing)
    script = QWebEngineScript()
    script.setName(KEEPALIVE_NAME)
    script.setSourceCode(resource_path("app", "automation", "js", "keepalive.js").read_text(encoding="utf-8"))
    script.setInjectionPoint(QWebEngineScript.InjectionPoint.DocumentCreation)
    script.setWorldId(QWebEngineScript.ScriptWorldId.MainWorld)
    script.setRunsOnSubFrames(False)
    scripts.insert(script)


NETWORK_CAPTURE_NAME = "resume-ai-network-capture"


def install_network_capture(profile: QWebEngineProfile) -> None:
    """Keep a copy of the JSON each page loads, for the job extractor (see js/netcapture.js).

    Runs before the page's own scripts, in the page's world, top frame only.
    Read-only, and the copies never leave the page.
    """
    scripts = profile.scripts()
    for existing in scripts.find(NETWORK_CAPTURE_NAME):
        scripts.remove(existing)
    script = QWebEngineScript()
    script.setName(NETWORK_CAPTURE_NAME)
    script.setSourceCode(resource_path("app", "automation", "js", "netcapture.js").read_text(encoding="utf-8"))
    script.setInjectionPoint(QWebEngineScript.InjectionPoint.DocumentCreation)
    script.setWorldId(QWebEngineScript.ScriptWorldId.MainWorld)
    script.setRunsOnSubFrames(False)
    scripts.insert(script)
