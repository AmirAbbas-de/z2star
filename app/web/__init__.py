"""ساخت اپلیکیشن FastAPI پنل مدیریت."""
from __future__ import annotations

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles
from starlette.middleware.sessions import SessionMiddleware

from app.config import settings
from app.web.routes import auth_middleware, router


def create_app() -> FastAPI:
    app = FastAPI(title="VPN Shop Admin Panel", docs_url=None, redoc_url=None, openapi_url=None)
    # ترتیب مهم است: auth داخلی‌تر از سشن باشد تا به request.session دسترسی داشته باشد
    app.middleware("http")(auth_middleware)
    app.add_middleware(SessionMiddleware, secret_key=settings.session_secret, same_site="lax")
    app.mount("/static", StaticFiles(directory="app/web/static"), name="static")
    app.include_router(router)
    return app
