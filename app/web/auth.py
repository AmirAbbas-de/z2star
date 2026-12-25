"""ابزارهای احراز هویت پنل (سشن + CSRF)."""
from __future__ import annotations

import secrets

from fastapi import Request
from fastapi.responses import RedirectResponse


class CSRFError(Exception):
    """توکن CSRF نامعتبر بود."""


def is_logged_in(request: Request) -> bool:
    return bool(request.session.get("admin"))


def login_redirect(request: Request) -> RedirectResponse:
    return RedirectResponse("/login", status_code=303)


def ensure_csrf(request: Request) -> str:
    token = request.session.get("csrf")
    if not token:
        token = secrets.token_hex(16)
        request.session["csrf"] = token
    return token


async def checked_form(request: Request) -> dict:
    """خواندن فرم + بررسی توکن CSRF."""
    form = await request.form()
    token = request.session.get("csrf")
    submitted = str(form.get("_csrf", ""))
    if not token or submitted != token:
        raise CSRFError()
    return {k: form[k] for k in form.keys()}
