"""Calls to the database functions on Supabase (the direct desktop sync).

The desktop signs in with Supabase already; with that session it calls the
`desktop_*` functions through Supabase's REST endpoint:

    POST {SUPABASE_URL}/rest/v1/rpc/<function>   apikey: <publishable key>
                                                Authorization: Bearer <the user's token>

Only the public (publishable) key and the user's own token are used. Every
function checks the caller itself (row-level security and `auth.uid()`), so
nothing on this PC can reach another account's data.
"""

from __future__ import annotations

import logging
from typing import Any

import httpx

from app.config import AppConfig
from app.services.auth import AuthError, AuthService
from app.sync.api_client import ApiError, OfflineError

log = logging.getLogger(__name__)

#: The only functions the desktop calls. Anything else is refused before it leaves the PC.
#: (Besides these, it reads one table: the active resume template, for PDF and DOCX files.)
FUNCTIONS = frozenset(
    {"desktop_me", "desktop_sync_heads", "desktop_sync_exchange", "desktop_fetch_resumes", "desktop_claim_job"}
)


class SupabaseRpc:
    def __init__(self, config: AppConfig, auth: AuthService, http: httpx.AsyncClient | None = None) -> None:
        self.base_url = config.supabase_url.rstrip("/")
        self.key = config.supabase_publishable_key
        self.auth = auth
        self.http = http or httpx.AsyncClient(timeout=httpx.Timeout(60.0, connect=15.0))

    async def call(self, function: str, **args: Any) -> Any:
        """Call one `desktop_*` function as the signed-in user and return its JSON result."""
        if function not in FUNCTIONS:
            raise ValueError(f"not a desktop function: {function}")
        return await self._request("POST", f"/rest/v1/rpc/{function}", function, json=args)

    async def active_template(self) -> dict[str, Any] | None:
        """The active resume template's settings (every signed-in user may read them), or None."""
        rows = await self._request(
            "GET",
            "/rest/v1/resume_templates",
            "resume_templates",
            params={"select": "config", "is_active": "eq.true", "limit": "1"},
        )
        if isinstance(rows, list) and rows and isinstance(rows[0], dict) and isinstance(rows[0].get("config"), dict):
            return dict(rows[0]["config"])
        return None

    async def _request(
        self, method: str, path: str, label: str, *, json: Any = None, params: dict[str, str] | None = None
    ) -> Any:
        if not self.base_url or not self.key:
            raise ApiError("The app is not set up: SUPABASE_URL and SUPABASE_PUBLISHABLE_KEY are missing.", "SETUP")
        for attempt in (1, 2):
            try:
                token = await self.auth.access_token()
            except AuthError as error:
                if error.code == "network":
                    raise OfflineError("Supabase could not be reached. Check your internet connection.") from error
                raise ApiError(error.message, "UNAUTHENTICATED", 401) from error
            try:
                response = await self.http.request(
                    method,
                    f"{self.base_url}{path}",
                    json=json,
                    params=params,
                    headers={
                        "apikey": self.key,
                        "Authorization": f"Bearer {token}",
                        "Accept": "application/json",
                        "Content-Type": "application/json",
                    },
                )
            except httpx.HTTPError as error:
                raise OfflineError("Supabase could not be reached. Check your internet connection.") from error
            if response.status_code == 401 and attempt == 1:
                # The token expired between the check and the call: refresh once.
                try:
                    await self.auth.refresh()
                except AuthError as error:
                    if error.code == "network":
                        raise OfflineError("Supabase could not be reached.") from error
                    raise ApiError(error.message, "UNAUTHENTICATED", 401) from error
                continue
            if response.status_code >= 400:
                raise self._error(label, response)
            try:
                return response.json()
            except ValueError as error:
                raise ApiError("Supabase sent an answer the app could not read.", "BAD_RESPONSE") from error
        raise ApiError("Your session has ended. Sign in again.", "UNAUTHENTICATED", 401)

    @staticmethod
    def _error(function: str, response: httpx.Response) -> ApiError:
        code, message = "", ""
        try:
            payload = response.json()
            if isinstance(payload, dict):
                code = str(payload.get("hint") or payload.get("code") or "")
                message = str(payload.get("message") or "")
        except ValueError:
            pass
        status = response.status_code
        # Ids, codes and statuses only: a database message can quote what was sent.
        log.warning("rpc.failed function=%s status=%s code=%s", function, status, code)
        if status in (401, 403) or code in ("28000", "42501", "PGRST301", "PGRST302"):
            return ApiError("Your session has ended. Sign in again.", "UNAUTHENTICATED", status)
        if code == "rate_limited" or status == 429:
            return ApiError("Too many sync requests. The app will try again shortly.", "RATE_LIMITED", status)
        if status == 404 or code in ("PGRST202", "42883"):
            return ApiError(
                "The database does not have the desktop sync functions yet. Run the latest migration first.",
                "NOT_FOUND",
                status,
            )
        if status == 402:
            return ApiError("Supabase refused the request: the project's plan limit was reached.", "PAYMENT", status)
        if status >= 500:
            return ApiError("Supabase had a problem. The app will try again shortly.", "SERVER", status)
        return ApiError(f"Supabase refused the request: {message[:160] or status}", code or "REFUSED", status)

    async def close(self) -> None:
        await self.http.aclose()
