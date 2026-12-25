"""تست‌های رگرسیون: احراز هویت، نشست منقضی، نرمال‌سازی URL، CSRF (v3) و خطاهای متمایز کلاینت 3x-ui."""
import json
import logging
import ssl
import urllib.parse

import httpx
import pytest

from app.services.xui import XUIError, XUIPanel


LOGIN_PATH = "/login"
LIST_PATH = "/panel/api/inbounds/list"
CSRF_PATH = "/csrf-token"
CSRF_TOKEN = "csrf-token-value-123"


class FakePanelSite(httpx.AsyncBaseTransport):
    """پنل شبیه‌سازی‌شده با کنترل رفتار مسیرهای محافظت‌شده.

    flavor="legacy": 3x-ui نسخه 2.x — بدون /csrf-token؛ POST بدون CSRF؛ نشست منقضی → 403/redirect/html
    flavor="v3": 3x-ui نسخه 3.x — GET /csrf-token لازم است و همه POSTها هدر X-CSRF-Token می‌خواهند (وگرنه 403)

    رفتارهای موقتی (403json/redirect/html) فقط روی «اولین» درخواست محافظت‌شده اعمال می‌شوند
    (شبیه‌سازی منقضی‌شدن نشست)؛ سپس سشن معتبر فرض می‌شود. رفتار 404 همیشگی است.
    """

    ONCE_BEHAVIORS = ("403json", "redirect", "html")

    def __init__(self, protected_behavior: str = "ok", valid_creds=("admin", "secret"), flavor: str = "legacy"):
        self.requests: list[tuple[str, str, int]] = []
        self.logged_in = False
        self.protected_behavior = protected_behavior
        self.pending_once = protected_behavior in self.ONCE_BEHAVIORS
        self.valid_creds = valid_creds
        self.flavor = flavor
        self.post_bodies: list[dict] = []      # فرم‌ها (urlencoded)
        self.post_json_bodies: list[dict] = [] # بدنه‌های JSON
        self.post_headers: list[dict] = []

    def _csrf_ok(self, request: httpx.Request) -> bool:
        if self.flavor != "v3":
            return True
        return request.headers.get("X-CSRF-Token") == CSRF_TOKEN

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        method, path = request.method, request.url.path

        if method == "POST" and path.endswith(LOGIN_PATH):
            if self.flavor == "v3" and not self._csrf_ok(request):
                self.requests.append((method, path, 403))
                return httpx.Response(403, content=b"<html>403 forbidden</html>")
            body = urllib.parse.parse_qs(request.content.decode())
            creds = (body.get("username", [""])[0], body.get("password", [""])[0])
            self.post_bodies.append(body)
            self.post_headers.append(dict(request.headers))
            if creds == self.valid_creds:
                self.logged_in = True
                self.requests.append((method, path, 200))
                return httpx.Response(200, json={"success": True}, headers={"set-cookie": "3x-ui=good"})
            self.requests.append((method, path, 200))
            return httpx.Response(200, json={"success": False, "msg": "wrong credentials"})

        if method == "POST" and request.headers.get("content-type", "").startswith("application/json"):
            self.post_json_bodies.append(json.loads(request.content.decode()))
            self.post_headers.append(dict(request.headers))
            if self.flavor == "v3" and not self._csrf_ok(request):
                self.requests.append((method, path, 403))
                return httpx.Response(403, content=b"<html>403 forbidden</html>")
            self.requests.append((method, path, 200))
            return httpx.Response(200, json={"success": True})

        if method == "GET" and path.endswith(CSRF_PATH):
            self.requests.append((method, path, 200))
            if self.flavor == "v3":
                return httpx.Response(
                    200,
                    json={"success": True, "obj": CSRF_TOKEN},
                    headers={"set-cookie": "3x-ui=session-init"},
                )
            return httpx.Response(404, content=b"<html>not found</html>")

        if method == "GET" and path.endswith("/"):
            self.requests.append((method, path, 200))
            return httpx.Response(200, content=b"<html><body>login page</body></html>", headers={"set-cookie": "3x-ui=init"})

        if method == "GET" and path.endswith(LOGIN_PATH):
            self.requests.append((method, path, 200))
            return httpx.Response(200, content=b"<html><body>login page</body></html>")

        if path.endswith(LIST_PATH):
            if self.protected_behavior == "404":
                # مسیر API اصلا روی این پنل وجود ندارد؛ همیشه 404
                self.requests.append((method, path, 404))
                return httpx.Response(404, content=b"<html>not found</html>")
            if self.flavor == "v3" and request.method == "GET" and not self.logged_in:
                # بدون لاگین، پنل به صفحه ورود هدایت می‌کند
                self.requests.append((method, path, -1))
                return httpx.Response(302, headers={"location": LOGIN_PATH}, content=b"")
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

        # سایر مسیرها (addClient و ...) — بدون سشن/CSRF رد می‌شوند مثل پنل واقعی
        if self.flavor == "v3" and not (self.logged_in and self._csrf_ok(request)):
            self.requests.append((method, path, 403))
            return httpx.Response(403, content=b"<html>403 forbidden</html>")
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


def _mk(behavior: str, url: str = "https://panel.example.com:2053", flavor: str = "legacy") -> tuple[XUIPanel, FakePanelSite]:
    site = FakePanelSite(protected_behavior=behavior, flavor=flavor)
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
    assert site.requests[0] == ("GET", CSRF_PATH, 200)  # مقداردهی سشن اول
    assert any(r[0] == "POST" and r[1].endswith(LOGIN_PATH) for r in site.requests)
    # فقط یک بار لاگین، بدون لاگین تکراری برای درخواست‌های بعدی
    logins = [r for r in site.requests if r[1].endswith(LOGIN_PATH) and r[0] == "POST"]
    assert len(logins) == 1


@pytest.mark.asyncio
async def test_legacy_flavor_detected_when_no_csrf_endpoint():
    panel, site = _mk("ok")
    try:
        await panel.get_inbounds()
        assert panel.api_flavor == "legacy"
    finally:
        await panel.close()


@pytest.mark.asyncio
async def test_cookie_persists_across_requests():
    """کوکی سشن دریافتی در همان کلاینت حفظ می‌شود."""
    panel, site = _mk("ok")
    try:
        await panel.get_inbounds()
        cookies = panel._client.cookies
        assert "3x-ui" in cookies
    finally:
        await panel.close()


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


# ---------- فلوور v3: CSRF ----------

@pytest.mark.asyncio
async def test_v3_flavor_detected_and_csrf_sent_on_login():
    panel, site = _mk("ok", flavor="v3")
    try:
        await panel.get_inbounds()
        assert panel.api_flavor == "v3"
        assert panel._csrf_token == CSRF_TOKEN
        # لاگین باید با هدر CSRF ارسال شده باشد (هدرهای httpx lowercase هستند)
        login_headers = site.post_headers[0] if site.post_headers else {}
        assert login_headers.get("x-csrf-token") == CSRF_TOKEN
    finally:
        await panel.close()


@pytest.mark.asyncio
async def test_v3_login_without_session_403_then_retry_with_token():
    """سناریوی production: POST /login بدون سشن اولیه → 403؛ کد باید اول csrf-token بگیرد."""
    panel, site = _mk("ok", flavor="v3")
    try:
        # مستقیم login: باید خودش init_session را صدا بزند و با توکن موفق شود
        await panel.login()
        assert panel._logged_in
        # هیچ درخواستی به 403 نخورده باشد
        assert all(r[2] != 403 for r in site.requests)
    finally:
        await panel.close()


@pytest.mark.asyncio
async def test_v3_protected_api_403_triggers_full_reauth_and_retry():
    """403 روی API محافظت‌شده (CSRF/سشن منقضی) → re-init + relogin + تکرار موفق."""
    panel, site = _mk("ok", flavor="v3")
    try:
        await panel.get_inbounds()  # لاگین اولیه موفق
        site.logged_in = False  # سشن را در سمت پنل منقضی کن
        site.pending_once = False
        # کلاینت هنوز فکر می‌کند لاگین است → 403 می‌گیرد → reauth → retry
        inbounds = await panel.get_inbounds()
        assert len(inbounds) == 1
        logins = [r for r in site.requests if r[1].endswith(LOGIN_PATH) and r[0] == "POST"]
        assert len(logins) >= 2
        csrf_fetches = [r for r in site.requests if r[1].endswith(CSRF_PATH)]
        assert len(csrf_fetches) >= 2  # init اولیه + init مجدد
    finally:
        await panel.close()


@pytest.mark.asyncio
async def test_v3_add_client_uses_new_endpoint_and_payload():
    """در v3.x افزودن کلاینت از /panel/api/clients/add با payload جدید است."""
    panel, site = _mk("ok", flavor="v3")
    try:
        await panel.get_inbounds()
        client = {"id": "uuid-9", "email": "tg1o1", "totalGB": 1024, "expiryTime": 1, "limitIp": 2, "tgId": "111", "subId": "sub1"}
        await panel.add_client(7, client)
        add_calls = [r for r in site.requests if r[0] == "POST" and r[1].endswith("/panel/api/clients/add")]
        assert len(add_calls) == 1
        # هیچ درخواستی به مسیر legacy زده نشود
        assert all(not r[1].endswith("/panel/inbound/addClient") for r in site.requests)
    finally:
        await panel.close()


@pytest.mark.asyncio
async def test_v3_tg_id_is_integer_in_payload():
    """در v3.x مدل Client تایید tgId عددی دارد و payload جدید ارسال می‌شود."""
    panel, site = _mk("ok", flavor="v3")
    try:
        await panel.get_inbounds()
        client = {"id": "u", "email": "e", "tgId": "123", "totalGB": 0, "expiryTime": 1, "limitIp": 0, "subId": "s"}
        await panel.add_client(1, client)
        assert len(site.post_json_bodies) == 1
        payload = site.post_json_bodies[0]
        assert payload["inboundIds"] == [1]
        assert payload["client"]["tgId"] == 123  # عدد، نه رشته
        assert payload["client"]["email"] == "e"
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
        assert exc.value.stage == "login"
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
async def test_session_init_failure_reports_stage():
    """اگر مقداردهی سشن با HTML 403 رد شود (مثلا WAF)، پیام مرحله init بدهد."""
    class ForbiddenSite(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            if request.method == "GET" and request.url.path.endswith(CSRF_PATH):
                return httpx.Response(403, content=b"<html>forbidden</html>")
            if request.method == "GET":
                return httpx.Response(403, content=b"<html>forbidden</html>")
            return httpx.Response(403, content=b"<html>forbidden</html>")

    panel = XUIPanel("https://panel.example.com", "admin", "secret", transport=ForbiddenSite())
    try:
        with pytest.raises(XUIError) as exc:
            await panel.get_inbounds()
        assert exc.value.stage == "session_init"
        assert "403" in str(exc.value)
    finally:
        await panel.close()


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
    finally:
        await panel.close()


@pytest.mark.asyncio
async def test_non_idempotent_operation_is_not_retried_on_network_error():
    """addClient نباید روی خطای شبکه دوباره زده شود (خطر ساخت کلاینت تکراری)."""
    broken = BrokenTransport(httpx.ConnectError("refused"))
    panel = XUIPanel("https://panel.example.com", "admin", "secret", transport=broken)
    try:
        with pytest.raises(XUIError) as e:
            await panel.add_client(1, {"id": "x", "email": "e"})
        assert e.value.kind == "network"
        assert broken.attempts == 1  # بدون retry
    finally:
        await panel.close()


# ---------- لاگ سانیتیزه ----------

@pytest.mark.asyncio
async def test_logs_never_contain_password_cookie_or_panel_path(caplog):
    """لاگ‌ها فقط مرحله/کد وضعیت/نوع محتوا دارند — بدون رمز، کوکی یا مسیر خصوصی پنل."""
    caplog.set_level(logging.INFO, logger="app.services.xui")
    panel, site = _mk("ok")
    try:
        await panel.get_inbounds()
    finally:
        await panel.close()
    text = "\n".join(r.getMessage() for r in caplog.records)
    assert "secret" not in text          # رمز
    assert "good" not in text            # مقدار کوکی
    assert "session-init" not in text    # مقدار کوکی init
    assert "/panel/api/inbounds/list" not in text  # مسیر خصوصی
    assert "login" in text or "session_init" in text  # مراحل لاگ می‌شوند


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
    assert "/abcdef/csrf-token" in paths
    assert "/abcdef/" in paths
    assert "/abcdef/login" in paths
    assert "/abcdef/panel/api/inbounds/list" in paths


@pytest.mark.asyncio
async def test_reset_traffic_falls_back_to_alternate_route():
    base_handler = FakePanelSite(protected_behavior="ok")

    async def handler_wrapper(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/panel/inbounds/1/u@x/resetTraffic"):
            return httpx.Response(404, content=b"<html>not found</html>")
        return await base_handler.handle_async_request(request)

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
