"""ابزارهای احراز هویت پنل (سشن + CSRF)."""
from __future__ import annotations

import secrets

from fastapi import HTTPException, Request
from fastapi.responses import RedirectResponse

from app.config import settings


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
        raise HTTPException(status_code=400, detail="درخواست نامعتبر است (CSRF)")
    return {k: form[k] for k in form.keys()}
