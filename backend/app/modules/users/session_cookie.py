"""Browser session cookie: the refresh token as an httpOnly cookie (audit 2026-11-27)."""

from __future__ import annotations

from fastapi import Request, Response

from app.modules.users.schemas import RefreshRequest, TokenResponse

# ── Browser sessions: refresh token in an httpOnly cookie (audit 2026-11-27) ──
#
# A browser that sends ``X-OE-Cookie-Auth: 1`` never sees its refresh token:
# the server sets it as an httpOnly, SameSite=Strict cookie scoped to the auth
# path and blanks it in the JSON body, so script (or an XSS) cannot read it
# out of storage. The access token stays short-lived and lives in page memory.
# The cookie is only ever READ together with that header: a custom header
# cannot be added by a cross-site form or image, and SameSite=Strict keeps
# the cookie off cross-site requests anyway. Clients without the header (API
# scripts, tests, the desktop shell before it upgrades) keep the JSON pair.
REFRESH_COOKIE = "oe_refresh"
COOKIE_MODE_HEADER = "x-oe-cookie-auth"
_REFRESH_COOKIE_PATH = "/api/v1/users/auth"


def _cookie_mode(request: Request) -> bool:
    return request.headers.get(COOKIE_MODE_HEADER, "").strip() == "1"


def _request_is_https(request: Request) -> bool:
    forwarded = request.headers.get("x-forwarded-proto", "").split(",")[0].strip().lower()
    return request.url.scheme == "https" or forwarded == "https"


def _browser_session(request: Request, response: Response, tokens: TokenResponse, remember: bool | None) -> TokenResponse:
    """Move the refresh token into the cookie for a cookie-mode browser."""
    if not _cookie_mode(request) or not tokens.refresh_token:
        return tokens
    from app.config import get_settings

    max_age = get_settings().jwt_refresh_expire_days * 86400 if remember else None
    response.set_cookie(
        REFRESH_COOKIE,
        tokens.refresh_token,
        max_age=max_age,
        path=_REFRESH_COOKIE_PATH,
        httponly=True,
        samesite="strict",
        secure=_request_is_https(request),
    )
    return tokens.model_copy(update={"refresh_token": ""})


def _refresh_token_from(request: Request, data: RefreshRequest | None) -> str | None:
    if data is not None and data.refresh_token:
        return data.refresh_token
    if _cookie_mode(request):
        return request.cookies.get(REFRESH_COOKIE) or None
    return None
