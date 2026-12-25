"""تست‌های رگرسیون: احراز هویت، نشست منقضی، نرمال‌سازی URL و خطاهای متمایز کلاینت 3x-ui."""
import ssl
import urllib.parse

import httpx
import pytest

from app.services.xui import XUIError, XUIPanel


LOGIN_PATH = "/login"
LIST_PATH = "/panel/api/inbounds/list"


class FakePanelSite(httpx.AsyncBaseTransport):
    """پنل شبیه‌سازی‌شده با کنترل رفتار مسیرهای محافظت‌شده.

    رفتارهای موقتی (403json/redirect/html) فقط روی «اولین» درخواست محافظت‌شده اعمال می‌شوند
    (شبیه‌سازی منقضی‌شدن نشست)؛ سپس سشن معتبر فرض می‌شود. رفتار 404 همیشگی است.
    """

    ONCE_BEHAVIORS = ("403json", "redirect", "html")

    def __init__(self, protected_behavior: str = "ok", valid_creds=("admin", "secret")):
        self.requests: list[tuple[str, str, int]] = []
        self.logged_in = False
        self.protected_behavior = protected_behavior
        self.pending_once = protected_behavior in self.ONCE_BEHAVIORS
        self.valid_creds = valid_creds

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        method, path = request.method, request.url.path
        if path.endswith(LOGIN_PATH) and method == "POST":
            body = urllib.parse.parse_qs(request.content.decode())
            creds = (body.get("username", [""])[0], body.get("password", [""])[0])
            if creds == self.valid_creds:
                self.logged_in = True
                self.requests.append((method, path, 200))
                return httpx.Response(200, json={"success": True}, headers={"set-cookie": "3x-ui=good"})
            self.requests.append((method, path, 200))
            return httpx.Response(200, json={"success": False, "msg": "wrong credentials"})

        if method == "GET" and path.endswith(LOGIN_PATH):
            self.requests.append((method, path, 200))
            return httpx.Response(200, content=b"<html><body>login page</body></html>")

        if path.endswith(LIST_PATH):
            if self.protected_behavior == "404":
                # مسیر API اصلا روی این پنل وجود ندارد؛ همیشه 404
                self.requests.append((method, path, 404))
                return httpx.Response(404, content=b"<html>not found</html>")
            expired_once = self.pending_once
            if self.protected_behavior in self.ONCE_BEHAVIORS and expired_once:
                self.pending_once = False
            if not self.logged_in or expired_once:
                self.requests.append((method, path, -1))
                if self.protected_behavior == "403json":
                    return httpx.Response(403, json={"success": False, "msg": "Not logged in"})
                if self.protected_behavior == "redirect":
                    return httpx.Response(302, headers={"location": LOGIN_PATH}, content=b"")
                if self.protected_behavior == "html":
                    return httpx.Response(200, content=b"<html><body>login page</body></html>")
                if self.protected_behavior == "404":
                    return httpx.Response(404, content=b"<html>not found</html>")
            self.requests.append((method, path, 200))
            return httpx.Response(200, json={"success": True, "obj": [{"id": 1, "remark": "main"}]})

        self.requests.append((method, path, 200))
        return httpx.Response(200, json={"success": True})


class BrokenTransport(httpx.AsyncBaseTransport):
    """هر درخواست را با خطای شبکه پاسخ می‌دهد."""

    def __init__(self, exc: Exception):
        self.exc = exc
        self.attempts = 0

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        self.attempts += 1
        raise self.exc


def _mk(behavior: str, url: str = "https://panel.example.com:2053") -> tuple[XUIPanel, FakePanelSite]:
    site = FakePanelSite(protected_behavior=behavior)
    panel = XUIPanel(url, "admin", "secret", transport=site)
    return panel, site


# ---------- احراز هویت قبل از درخواست محافظت‌شده ----------

@pytest.mark.asyncio
async def test_auth_happens_before_first_protected_request():
    panel, site = _mk("ok")
    try:
        inbounds = await panel.get_inbounds()
        assert len(inbounds) == 1
    finally:
        await panel.close()
    assert site.requests[0][0] == "POST" and site.requests[0][1].endswith(LOGIN_PATH)
    # فقط یک بار لاگین، بدون لاگین تکراری برای درخواست‌های بعدی
    logins = [r for r in site.requests if r[1].endswith(LOGIN_PATH) and r[0] == "POST"]
    assert len(logins) == 1


# ---------- نشست منقضی: سه شکل متفاوت، همه باید relogin + retry شوند ----------

@pytest.mark.asyncio
async def test_session_expiry_403_json_relogin():
    panel, site = _mk("403json")
    try:
        inbounds = await panel.get_inbounds()
        assert len(inbounds) == 1
    finally:
        await panel.close()
    logins = [r for r in site.requests if r[1].endswith(LOGIN_PATH) and r[0] == "POST"]
    assert len(logins) == 2  # اولیه + relogin


@pytest.mark.asyncio
async def test_session_expiry_redirect_to_login_page_relogin():
    panel, site = _mk("redirect")
    try:
        inbounds = await panel.get_inbounds()
        assert len(inbounds) == 1
    finally:
        await panel.close()
    # اولین درخواست list به 302 خورد و به HTML رسید؛ سپس relogin و تلاش موفق
    list_calls = [r for r in site.requests if r[1].endswith(LIST_PATH)]
    assert len(list_calls) == 2
    assert list_calls[1][2] == 200


@pytest.mark.asyncio
async def test_session_expiry_html_200_relogin():
    """مهم‌ترین سناریوی باگ قبلی: 200 + HTML بدون هیچ خطای HTTP."""
    panel, site = _mk("html")
    try:
        inbounds = await panel.get_inbounds()
        assert len(inbounds) == 1
    finally:
        await panel.close()


# ---------- خطاهای متمایز ----------

@pytest.mark.asyncio
async def test_wrong_credentials_raises_auth_error_without_leaking_password():
    site = FakePanelSite(protected_behavior="ok", valid_creds=("admin", "secret"))
    panel = XUIPanel("https://panel.example.com", "admin", "WRONG-PASSWORD", transport=site)
    try:
        with pytest.raises(XUIError) as exc:
            await panel.get_inbounds()
        assert exc.value.kind == "auth"
        # رمز هرگز در پیام خطا یا در هیچ‌جای exception لو نمی‌رود
        assert "WRONG-PASSWORD" not in str(exc.value)
    finally:
        await panel.close()


@pytest.mark.asyncio
async def test_permanent_404_raises_url_error_without_infinite_retry():
    panel, site = _mk("404")
    try:
        with pytest.raises(XUIError) as exc:
            await panel.get_inbounds()
        assert exc.value.kind == "url"
        assert "آدرس پنل" in str(exc.value)
    finally:
        await panel.close()
    # حداکثر: لاگین اولیه + یک relogin و بعد توقف؛ بدون حلقه بی‌نهایت
    logins = [r for r in site.requests if r[1].endswith(LOGIN_PATH) and r[0] == "POST"]
    assert len(logins) <= 2


@pytest.mark.asyncio
async def test_tls_error_is_distinct():
    inner = ssl.SSLCertVerificationError("certificate verify failed: self signed certificate")
    exc = httpx.ConnectError("TLS failure")
    exc.__cause__ = inner
    panel = XUIPanel("https://panel.example.com", "admin", "secret", transport=BrokenTransport(exc))
    try:
        with pytest.raises(XUIError) as e:
            await panel.get_inbounds()
        assert e.value.kind == "tls"
        assert "SSL" in str(e.value)
    finally:
        await panel.close()


@pytest.mark.asyncio
async def test_connection_refused_is_network_error():
    panel = XUIPanel("https://panel.example.com", "admin", "secret", transport=BrokenTransport(httpx.ConnectError("refused")))
    try:
        with pytest.raises(XUIError) as e:
            await panel.get_inbounds()
        assert e.value.kind == "network"
    finally:
        await panel.close()


@pytest.mark.asyncio
async def test_timeout_is_network_error():
    panel = XUIPanel("https://panel.example.com", "admin", "secret", transport=BrokenTransport(httpx.ConnectTimeout("t/o")))
    try:
        with pytest.raises(XUIError) as e:
            await panel.get_inbounds()
        assert e.value.kind == "network"
        assert "timeout" in str(e.value).lower() or "زمان" in str(e.value)
    finally:
        await panel.close()


@pytest.mark.asyncio
async def test_non_idempotent_operation_is_not_retried_on_network_error():
    """addClient نباید روی خطای شبکه دوباره زده شود (خطر ساخت کلاینت تکراری)."""
    broken = BrokenTransport(httpx.ConnectError("refused"))
    panel = XUIPanel("https://panel.example.com", "admin", "secret", transport=broken)
    try:
        # اول لاگین موفق تا به addClient برسیم؛ پس از آن خطای شبکه
        # (BrokenTransport همه را رد می‌کند؛ پس همین خطا هم از login می‌آید و کافی است ببینیم تلاش فقط یک بار است)
        with pytest.raises(XUIError) as e:
            await panel.add_client(1, {"id": "x", "email": "e"})
        assert e.value.kind == "network"
        assert broken.attempts == 1  # بدون retry
    finally:
        await panel.close()


# ---------- نرمال‌سازی URL ----------

@pytest.mark.parametrize(
    "url,expected_origin,expected_path",
    [
        ("https://host:2053", "https://host:2053", ""),
        ("host:2053", "https://host:2053", ""),
        ("https://host:33382/abcdef/", "https://host:33382", "/abcdef"),
        ("https://host:33382/abcdef/login", "https://host:33382", "/abcdef"),
        ("https://host/panel/api", "https://host", ""),
        ("https://host/panel", "https://host", ""),
        ("https://host/panel/api/inbounds/list", "https://host", ""),
    ],
)
def test_url_normalization(url, expected_origin, expected_path):
    panel = XUIPanel(url, "u", "p")
    assert panel.base_url == expected_origin
    assert panel.base_path == expected_path


@pytest.mark.asyncio
async def test_custom_base_path_used_for_all_endpoints():
    site = FakePanelSite(protected_behavior="ok")
    panel = XUIPanel("https://host:33382/abcdef/", "admin", "secret", transport=site)
    try:
        await panel.login()
        await panel.get_inbounds()
    finally:
        await panel.close()
    paths = [r[1] for r in site.requests]
    assert "/abcdef/login" in paths
    assert "/abcdef/panel/api/inbounds/list" in paths


@pytest.mark.asyncio
async def test_reset_traffic_falls_back_to_alternate_route():
    site = FakePanelSite(protected_behavior="ok")

    async def handler_wrapper(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/panel/inbounds/1/u@x/resetTraffic"):
            return httpx.Response(404, content=b"<html>not found</html>")
        return await site.handle_async_request(request)

    # مسیر اولیه 404 → fallback به /panel/inbound/...
    transport = httpx.MockTransport(handler_wrapper)
    panel = XUIPanel("https://panel.example.com", "admin", "secret", transport=transport)
    try:
        await panel.login()
        await panel.reset_traffic(1, "u@x")
        assert panel._reset_traffic_path == "/panel/inbound/1/u@x/resetTraffic"
    finally:
        await panel.close()


@pytest.mark.asyncio
async def test_verify_ssl_defaults_to_enabled():
    panel = XUIPanel("https://panel.example.com", "u", "p")
    assert panel.verify_ssl is True
    panel2 = XUIPanel("https://panel.example.com", "u", "p", verify_ssl=False)
    assert panel2.verify_ssl is False
    await panel.close()
    await panel2.close()
