"""کلاینت API پنل 3x-ui + سازنده کانفیگ‌ها (vmess / vless / trojan / ss).

نکته‌های مهم این پیاده‌سازی:
- احراز هویت **قبل از هر درخواست محافظت‌شده** انجام می‌شود (lazy، یک بار در هر instance).
- سشن کوکی‌ها در همان httpx.AsyncClient نگه داشته می‌شود.
- اگر نشست بین کار منقضی شود (401/403، پیام «Not logged in»، یا ریدایرکت به صفحه ورود/پاسخ HTML)،
  یک بار دوباره لاگین و همان درخواست تکرار می‌شود — عملیات هنوز اجرا نشده، پس retry امن است.
- خطاهای شبکه هرگز به‌صورت خودکار retry نمی‌شوند (عملیات غیر idempotent مثل addClient نباید دوباره زده شود).
- آدرس پنل با هر شکلی (با/بدون مسیر نصب، با /login یا /panel اضافی) نرمال می‌شود تا سگمنت تکراری ساخته نشود.
- TLS به‌صورت پیش‌فرض تایید می‌شود؛ فقط با پارامتر verify_ssl=False خاموش می‌گردد.
- هیچ اعتبارنامه یا کوکی‌ای لاگ یا در پیام خطا قرار نمی‌گیرد.

مسیرهای API مطابق 3x-ui (MHSanaei):
- ورود:  POST {base}/login
- لیست اینباند:  GET {base}/panel/api/inbounds/list
- افزودن کلاینت:  POST {base}/panel/inbound/addClient   body: {"id": <inbound_id>, "settings": "<json string>"}
- ویرایش کلاینت:  POST {base}/panel/inbound/updateClient/<client_uuid>
- حذف کلاینت:     POST {base}/panel/inbound/delClient/<client_uuid>
- ترافیک کلاینت:  GET  {base}/panel/api/inbounds/getClientTraffics/<email>
- ریست ترافیک:    POST {base}/panel/inbounds/<inbound_id>/<email>/resetTraffic
  (در برخی نسخه‌ها بدون s:  /panel/inbound/<inbound_id>/<email>/resetTraffic — به‌صورت خودکار fallback می‌شود)
"""
from __future__ import annotations

import base64
import json
import secrets
import time
import uuid as uuidlib
from typing import Any
from urllib.parse import quote, urlencode, urlparse

import httpx


class XUIError(Exception):
    """خطای ارتباط یا منطق پنل 3x-ui.

    kind یکی از:
      auth         اعتبارنامه اشتباه یا نشست قابل بازیابی نبود
      url          آدرس/مسیر پنل اشتباه است (404/405 یا HTML در مسیر API)
      tls          خطای تایید گواهی SSL
      network      قطع ارتباط، DNS، timeout
      bad_response پاسخ نامعتبر (JSON غیر dict یا خالی)
      panel        پیام خطای برگشتی از خود پنل
      generic      سایر
    """

    def __init__(self, message: str, kind: str = "generic", status: int | None = None):
        super().__init__(message)
        self.kind = kind
        self.status = status


# پسوندهای شناخته‌شده‌ای که اگر در انتهای آدرس پنل باشند حذف می‌شوند تا سگمنت تکراری ساخته نشود
_KNOWN_PATH_SUFFIXES = (
    "/panel/api/inbounds/list",
    "/panel/api/inbounds",
    "/panel/api",
    "/panel/inbounds",
    "/panel/inbound",
    "/panel",
    "/login",
    "/sub",
)


def _normalize_panel_url(raw: str) -> tuple[str, str]:
    """آدرس پنل را به (origin, base_path) نرمال می‌کند.

    مثال‌ها:
      https://host:2053                     -> (https://host:2053, "")
      https://host:33382/abcdef/            -> (https://host:33382, "/abcdef")
      https://host:33382/abcdef/login       -> (https://host:33382, "/abcdef")
      https://host/panel/api                -> (https://host, "")
      host:2053                             -> (https://host:2053, "")
    """
    raw = (raw or "").strip()
    if not raw:
        raise XUIError("آدرس پنل تنظیم نشده است؛ در بخش سرورها آدرس پنل 3x-ui را وارد کنید", kind="url")
    if not raw.startswith(("http://", "https://")):
        raw = "https://" + raw
    raw = raw.rstrip("/")
    parsed = urlparse(raw)
    path = (parsed.path or "").rstrip("/")
    # حذف پسوندهای شناخته‌شده تا مسیر API دوبار تکرار نشود (مثلا /panel/panel/api)
    changed = True
    while changed and path:
        changed = False
        low = path.lower()
        for suffix in _KNOWN_PATH_SUFFIXES:
            if low.endswith(suffix):
                path = path[: -len(suffix)].rstrip("/")
                changed = True
                break
    origin = f"{parsed.scheme}://{parsed.netloc}"
    return origin, path


def _session_message(msg: str) -> bool:
    """آیا پیام خطای پنل نشان‌دهنده منقضی‌شدن نشست است؟ (مثل «Not logged in» در 3x-ui)"""
    m = (msg or "").lower()
    return any(
        key in m
        for key in ("logged in", "login", "session", "time out", "timeout", "unauthorized", "未登录")
    )


def _load_json(value: Any) -> dict:
    if isinstance(value, dict):
        return value
    try:
        return json.loads(value or "{}")
    except (TypeError, ValueError):
        return {}


class XUIPanel:
    """یک سشن به یک پنل 3x-ui."""

    def __init__(
        self,
        base_url: str,
        username: str,
        password: str,
        verify_ssl: bool = True,
        timeout: float = 20.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ):
        self.base_url, self.base_path = _normalize_panel_url(base_url)
        self.display_url = f"{self.base_url}{self.base_path}"
        self.username = username
        self.password = password
        self.verify_ssl = bool(verify_ssl)
        self._logged_in = False
        self._reset_traffic_path: str | None = None  # مسیری که در این پنل جواب داد
        self._client = httpx.AsyncClient(
            base_url=self.base_url,
            timeout=timeout,
            verify=verify_ssl,
            follow_redirects=True,
            transport=transport,
        )

    def _p(self, path: str) -> str:
        """افزودن پیشوند مسیر نصب پنل به مسیر API (بدون سگمنت تکراری)."""
        if self.base_path and (path == self.base_path or path.startswith(self.base_path + "/")):
            return path
        return f"{self.base_path}{path}"

    async def close(self) -> None:
        await self._client.aclose()

    async def __aenter__(self) -> "XUIPanel":
        return self

    async def __aexit__(self, *exc) -> None:
        await self.close()

    # ---------- خطاها ----------

    def _network_error(self, e: httpx.HTTPError) -> XUIError:
        cause_text = str(getattr(e, "__cause__", None) or "")
        combined = f"{e} {cause_text}".lower()
        if "certificate" in combined or "ssl" in combined or "tls" in combined:
            return XUIError(
                "تایید گواهی SSL پنل ناموفق بود. اگر گواهی پنل self-signed است، گزینه «بررسی SSL پنل» را خاموش کنید؛ "
                "اگر معتبر است، اعتبار و دامنه گواهی را بررسی کنید.",
                kind="tls",
            )
        if isinstance(e, httpx.ConnectError):
            return XUIError(
                "اتصال به پنل برقرار نشد (اتصال رد شد). آدرس، پورت، فایروال و روشن بودن پنل را بررسی کنید.",
                kind="network",
            )
        if isinstance(e, httpx.TimeoutException):
            return XUIError("پنل در زمان مقرر پاسخ نداد (timeout). پورت و شبکه بین سرور و پنل را بررسی کنید.", kind="network")
        return XUIError(f"ارتباط با پنل برقرار نشد ({e.__class__.__name__})", kind="network")

    def _html_error(self, resp: httpx.Response) -> XUIError:
        if resp.status_code in (404, 405):
            return XUIError(
                f"مسیر API پنل پیدا نشد (HTTP {resp.status_code}). آدرس پنل را دقیقا مثل آدرس ورود در مرورگر وارد کنید "
                "(با پورت و مسیر نصب، بدون /login در انتها).",
                kind="url",
                status=resp.status_code,
            )
        return XUIError(
            f"پنل به‌جای پاسخ API یک صفحه HTML برگرداند (HTTP {resp.status_code}). "
            "معمولا یعنی آدرس پنل اشتباه است یا نشست معتبر نشد؛ آدرس و اعتبارنامه را بررسی کنید.",
            kind="url",
            status=resp.status_code,
        )

    @staticmethod
    def _bad_response_error(resp: httpx.Response) -> XUIError:
        return XUIError(
            f"پاسخ پنل قابل تفسیر نبود (HTTP {resp.status_code}، JSON نامعتبر). "
            "نسخه 3x-ui ممکن است با مسیرهای API این برنامه ناسازگار باشد.",
            kind="bad_response",
            status=resp.status_code,
        )

    # ---------- HTTP ----------

    async def _send(self, method: str, path: str, **kwargs) -> httpx.Response:
        try:
            return await self._client.request(method, self._p(path), **kwargs)
        except httpx.HTTPError as e:
            raise self._network_error(e) from e

    async def _read_json(self, resp: httpx.Response) -> tuple[str, dict | None]:
        """نوع پاسخ: json | html | invalid  +  dict در صورت JSON."""
        body = (resp.text or "").lstrip()
        if body.startswith("<"):
            return "html", None
        try:
            data = json.loads(body)
        except ValueError:
            return "invalid", None
        if not isinstance(data, dict):
            return "invalid", None
        return "json", data

    # ---------- auth ----------

    async def login(self) -> dict:
        try:
            resp = await self._client.post(
                self._p("/login"), data={"username": self.username, "password": self.password}
            )
        except httpx.HTTPError as e:
            raise self._network_error(e) from e
        kind, data = await self._read_json(resp)
        if kind != "json":
            raise self._html_error(resp)
        if not data.get("success"):
            msg = str(data.get("msg") or "")
            raise XUIError(
                f"ورود به پنل ناموفق بود: {msg or 'نام کاربری یا رمز اشتباه است'}. "
                "اعتبارنامه پنل 3x-ui را در بخش «سرورها» بررسی کنید.",
                kind="auth",
                status=resp.status_code,
            )
        self._logged_in = True
        return data

    async def _ensure_logged_in(self) -> None:
        if not self._logged_in:
            await self.login()

    async def _reauthenticate(self) -> None:
        self._logged_in = False
        await self.login()

    # ---------- core request ----------

    async def _request(self, method: str, path: str, *, reauthenticate: bool = True, **kwargs) -> dict:
        # احراز هویت قبل از هر درخواست محافظت‌شده
        await self._ensure_logged_in()
        resp = await self._send(method, path, **kwargs)
        kind, data = await self._read_json(resp)

        # پاسخ HTML: نشست منقضی شده و پنل به صفحه ورود هدایت کرده (با follow_redirects به HTML 200 می‌رسیم)
        if kind == "html" and reauthenticate:
            await self._reauthenticate()
            resp = await self._send(method, path, **kwargs)
            kind, data = await self._read_json(resp)
            if kind != "json":
                raise self._html_error(resp)
        elif kind in ("html", "invalid"):
            raise self._html_error(resp) if kind == "html" else self._bad_response_error(resp)

        if resp.status_code in (401, 403):
            if reauthenticate:
                await self._reauthenticate()
                # عملیات هنوز اجرا نشده؛ تکرار امن است
                return await self._request(method, path, reauthenticate=False, **kwargs)
            raise XUIError(
                f"دسترسی به پنل رد شد (HTTP {resp.status_code}). اعتبارنامه یا دسترسی کاربر پنل را بررسی کنید.",
                kind="auth",
                status=resp.status_code,
            )

        if kind == "invalid":
            raise self._bad_response_error(resp)

        if data.get("success") is False:
            msg = str(data.get("msg") or "")
            if reauthenticate and _session_message(msg):
                # نشست منقضی؛ هنوز عملیاتی انجام نشده → لاگین مجدد و تکرار
                await self._reauthenticate()
                return await self._request(method, path, reauthenticate=False, **kwargs)
            raise XUIError(msg or "خطای ناشناخته از پنل", kind="panel", status=resp.status_code)

        return data

    # ---------- API ----------

    async def get_inbounds(self) -> list[dict]:
        data = await self._request("GET", "/panel/api/inbounds/list")
        obj = data.get("obj") or data.get("data") or []
        if not isinstance(obj, list):
            raise XUIError("پاسخ نامعتبر هنگام دریافت اینباندها", kind="bad_response")
        return obj

    async def add_client(self, inbound_id: int, client: dict) -> dict:
        return await self._request(
            "POST",
            "/panel/inbound/addClient",
            json={"id": int(inbound_id), "settings": json.dumps({"clients": [client]})},
        )

    async def update_client(self, inbound_id: int, client: dict) -> dict:
        return await self._request(
            "POST",
            f"/panel/inbound/updateClient/{client['id']}",
            json={"id": int(inbound_id), "settings": json.dumps({"clients": [client]})},
        )

    async def delete_client(self, inbound_id: int, client_uuid: str) -> dict:
        return await self._request(
            "POST",
            f"/panel/inbound/delClient/{client_uuid}",
            json={"id": int(inbound_id)},
        )

    async def get_client_traffic(self, email: str) -> dict | None:
        data = await self._request("GET", f"/panel/api/inbounds/getClientTraffics/{email}")
        return data.get("obj") or data.get("data")

    async def reset_traffic(self, inbound_id: int, email: str) -> dict:
        """ریست ترافیک کلاینت؛ در برخی نسخه‌های 3x-ui مسیر بدون «s» است → fallback خودکار.

        ریست ترافیک idempotent است (نتیجه نهایی همیشه صفر شدن مصرف است)، پس تلاش روی مسیر دوم امن است.
        """
        primary = f"/panel/inbounds/{int(inbound_id)}/{email}/resetTraffic"
        alternate = f"/panel/inbound/{int(inbound_id)}/{email}/resetTraffic"
        candidates: list[str] = []
        for candidate in ([self._reset_traffic_path] if self._reset_traffic_path else []) + [primary, alternate]:
            if candidate not in candidates:
                candidates.append(candidate)
        last_error: XUIError | None = None
        for candidate in candidates:
            try:
                data = await self._request("POST", candidate)
                self._reset_traffic_path = candidate
                return data
            except XUIError as e:
                if e.kind == "url" and e.status == 404:
                    last_error = e
                    continue
                raise
        raise last_error or XUIError("ریست ترافیک روی پنل ممکن نشد", kind="url")


# ---------- ساخت کلاینت و کانفیگ ----------


def new_sub_id() -> str:
    return secrets.token_hex(8)


def make_client(
    inbound: dict,
    email: str,
    total_bytes: int,
    expiry_ms: int,
    limit_ip: int = 2,
    tg_id: int | None = None,
    sub_id: str | None = None,
    enable: bool = True,
) -> dict:
    """ساخت آبجکت کلاینت برای ارسال به addClient."""
    protocol = (inbound.get("protocol") or "").lower()
    stream = _load_json(inbound.get("streamSettings"))
    client = {
        "id": str(uuidlib.uuid4()),
        "flow": "",
        "email": email,
        "limitIp": int(limit_ip or 0),
        "totalGB": int(total_bytes or 0),
        "expiryTime": int(expiry_ms),
        "enable": enable,
        "tgId": str(tg_id or ""),
        "subId": sub_id or new_sub_id(),
        "reset": 0,
    }
    # برای VLESS روی Reality حتما flow لازم است
    if protocol == "vless" and stream.get("security") == "reality":
        client["flow"] = "xtls-rprx-vision"
    return client


def endpoint_for(inbound: dict, server_host: str) -> tuple[str, int]:
    """آدرس و پورتی که کاربر باید به آن وصل شود (اگر externalProxy باشد همان)."""
    stream = _load_json(inbound.get("streamSettings"))
    ext = stream.get("externalProxy") or []
    if isinstance(ext, list) and ext:
        first = ext[0] or {}
        host = first.get("dest") or server_host
        port = first.get("port") or inbound.get("port") or 443
        return str(host), int(port)
    return server_host, int(inbound.get("port") or 0)


def _reality_params(stream: dict) -> dict:
    rs = stream.get("realitySettings") or {}
    inner = rs.get("settings") or {}
    params: dict = {}
    sni_list = rs.get("serverNames") or []
    if sni_list:
        params["sni"] = str(sni_list[0])
    pbk = inner.get("publicKey") or rs.get("publicKey") or rs.get("mldsa65Verify")
    if pbk:
        params["pbk"] = str(pbk)
    fp = inner.get("fingerprint") or rs.get("fingerprint") or "chrome"
    params["fp"] = str(fp)
    sid_list = rs.get("shortIds") or []
    if sid_list and sid_list[0]:
        params["sid"] = str(sid_list[0])
    spx = rs.get("spiderX")
    if spx:
        params["spx"] = str(spx)
    return params


def _tls_params(stream: dict) -> dict:
    ts = stream.get("tlsSettings") or {}
    params = {"sni": str(ts.get("serverName") or ""), "fp": "chrome"}
    return {k: v for k, v in params.items() if v}


def _network_params(stream: dict, network: str) -> dict:
    params: dict = {}
    if network == "ws":
        ws = stream.get("wsSettings") or {}
        params["path"] = str(ws.get("path") or "/")
        host_header = (ws.get("headers") or {}).get("Host")
        if isinstance(host_header, list):
            host_header = host_header[0] if host_header else None
        if host_header:
            params["host"] = str(host_header)
    elif network == "grpc":
        gs = stream.get("grpcSettings") or {}
        params["serviceName"] = str(gs.get("serviceName") or "")
    elif network in ("xhttp", "splithttp"):
        xs = stream.get("xhttpSettings") or {}
        params["path"] = str(xs.get("path") or "/")
    return params


def build_links(inbound: dict, client: dict, server_host: str) -> list[str]:
    """ساخت لینک کانفیگ برای یک کلاینت روی یک اینباند."""
    protocol = (inbound.get("protocol") or "").lower()
    settings = _load_json(inbound.get("settings"))
    stream = _load_json(inbound.get("streamSettings"))
    host, port = endpoint_for(inbound, server_host)
    remark = str(client.get("email") or inbound.get("remark") or "config")
    security = str(stream.get("security") or "none")
    network = str(stream.get("network") or "tcp")

    if protocol == "vmess":
        vm = {
            "v": "2",
            "ps": remark,
            "add": str(host),
            "port": str(port),
            "id": str(client.get("id")),
            "aid": "0",
            "scy": "auto",
            "net": network,
            "type": "none",
            "host": "",
            "path": "",
            "tls": "",
            "sni": "",
            "fp": "",
        }
        if network == "ws":
            np = _network_params(stream, network)
            vm["path"] = np.get("path", "")
            vm["host"] = np.get("host", "")
        elif network == "grpc":
            gs = stream.get("grpcSettings") or {}
            vm["path"] = str(gs.get("serviceName") or "")
        if security in ("tls", "reality"):
            vm["tls"] = "tls"
            if security == "tls":
                tp = _tls_params(stream)
                vm["sni"] = tp.get("sni", "")
                vm["fp"] = tp.get("fp", "")
            else:
                rp = _reality_params(stream)
                vm["sni"] = rp.get("sni", "")
                vm["fp"] = rp.get("fp", "")
        raw = json.dumps(vm, ensure_ascii=False, separators=(",", ":")).encode()
        return ["vmess://" + base64.b64encode(raw).decode()]

    if protocol == "vless":
        params = {"type": network, "security": security}
        if security == "reality":
            params.update(_reality_params(stream))
        elif security == "tls":
            params.update(_tls_params(stream))
        params.update(_network_params(stream, network))
        if client.get("flow"):
            params["flow"] = str(client["flow"])
        query = urlencode({k: v for k, v in params.items() if v != ""})
        return [f"vless://{client['id']}@{host}:{port}?{query}#{quote(remark)}"]

    if protocol == "trojan":
        params = {"type": network, "security": security}
        if security == "tls":
            params.update(_tls_params(stream))
        elif security == "reality":
            params.update(_reality_params(stream))
        params.update(_network_params(stream, network))
        query = urlencode({k: v for k, v in params.items() if v != ""})
        return [f"trojan://{quote(str(client['id']))}@{host}:{port}?{query}#{quote(remark)}"]

    if protocol == "shadowsocks":
        method = str(settings.get("method") or "aes-128-gcm")
        userinfo = base64.b64encode(f"{method}:{client['id']}".encode()).decode()
        return [f"ss://{userinfo}@{host}:{port}#{quote(remark)}"]

    return []


def build_sub_link(sub_base_url: str | None, sub_id: str | None) -> str | None:
    """لینک اشتراک (اگر در پنل 3x-ui سابسکریپشن فعال باشد)."""
    if not sub_base_url or not sub_id:
        return None
    return f"{sub_base_url.rstrip('/')}/{sub_id}"


def ms_to_utc_naive(ms: int):
    """تبدیل میلی‌ثانیه epoch به datetime UTC naive."""
    from datetime import datetime, timezone

    return datetime.fromtimestamp(int(ms) / 1000, tz=timezone.utc).replace(tzinfo=None)


def now_ms() -> int:
    return int(time.time() * 1000)
