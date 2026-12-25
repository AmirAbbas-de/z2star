"""ساخت اپلیکیشن FastAPI پنل مدیریت."""
from __future__ import annotations

from fastapi import FastAPI, Request
from fastapi.responses import RedirectResponse
from fastapi.staticfiles import StaticFiles
from starlette.middleware.sessions import SessionMiddleware

from app.config import settings
from app.web.auth import CSRFError
from app.web.routes import auth_middleware, router


def create_app() -> FastAPI:
    app = FastAPI(title="VPN Shop Admin Panel", docs_url=None, redoc_url=None, openapi_url=None)
    # ترتیب مهم است: auth داخلی‌تر از سشن باشد تا به request.session دسترسی داشته باشد
    app.middleware("http")(auth_middleware)
    app.add_middleware(SessionMiddleware, secret_key=settings.session_secret, same_site="lax")
    app.mount("/static", StaticFiles(directory="app/web/static"), name="static")
    app.include_router(router)

    # خطای CSRF: به‌جای 400، با پیام به همان صفحه برمی‌گردیم
    @app.exception_handler(CSRFError)
    async def csrf_handler(request: Request, exc: CSRFError):
        request.session.setdefault("flash", []).append(
            {"kind": "warning", "text": "نشست شما منقضی شده بود؛ لطفا دوباره تلاش کنید"}
        )
        back = request.headers.get("referer") or "/"
        return RedirectResponse(back, status_code=303)

    return app
