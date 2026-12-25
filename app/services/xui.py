"""کلاینت API پنل 3x-ui + سازنده کانفیگ‌ها (vmess / vless / trojan / ss).

نکته‌ها:
- ورود:  POST /login  (کوکی سشن 3x-ui)
- لیست اینباند:  GET /panel/api/inbounds/list
- افزودن کلاینت:  POST /panel/inbound/addClient   body: {"id": <inbound_id>, "settings": "<json string>"}
- ویرایش کلاینت:  POST /panel/inbound/updateClient/<client_uuid>
- حذف کلاینت:     POST /panel/inbound/delClient/<client_uuid>
- ریست ترافیک:    POST /panel/inbounds/<inbound_id>/<email>/resetTraffic
- ترافیک کلاینت:  GET  /panel/api/inbounds/getClientTraffics/<email>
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
    """خطای ارتباط یا منطق پنل 3x-ui."""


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
        verify_ssl: bool = False,
        timeout: float = 20.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ):
        if not base_url:
            raise XUIError("آدرس پنل تنظیم نشده است")
        raw = base_url.strip()
        if not raw.startswith(("http://", "https://")):
            raw = "https://" + raw
        raw = raw.rstrip("/")
        parsed = urlparse(raw)
        # اگر پنل روی وب‌پث سفارشی نصب شده (مثل https://host:port/abcdef/)،
        # این پیشوند باید به همه مسیرهای API اضافه شود.
        self.base_path = (parsed.path or "").rstrip("/")
        self.base_url = f"{parsed.scheme}://{parsed.netloc}"
        self.display_url = raw
        self.username = username
        self.password = password
        self._client = httpx.AsyncClient(
            base_url=self.base_url,
            timeout=timeout,
            verify=verify_ssl,
            follow_redirects=True,
            transport=transport,
        )

    def _p(self, path: str) -> str:
        """افزودن پیشوند مسیر پنل به مسیر API."""
        return f"{self.base_path}{path}"

    async def close(self) -> None:
        await self._client.aclose()

    async def __aenter__(self) -> "XUIPanel":
        return self

    async def __aexit__(self, *exc) -> None:
        await self.close()

    # ---------- auth ----------

    async def login(self) -> dict:
        try:
            resp = await self._client.post(self._p("/login"), data={"username": self.username, "password": self.password})
        except httpx.HTTPError as e:
            raise XUIError(f"ارتباط با پنل برقرار نشد ({e.__class__.__name__})") from e
        try:
            data = resp.json()
        except ValueError as e:
            raise XUIError(self._bad_response_error(resp.status_code)) from e
        if not data.get("success"):
            raise XUIError(f"ورود به پنل ناموفق بود: {data.get('msg') or 'نام کاربری یا رمز اشتباه است'}")
        return data

    def _bad_response_error(self, status_code: int) -> str:
        text = f"پاسخ نامعتبر از پنل (HTTP {status_code})"
        if status_code in (404, 405):
            text += " — آدرس پنل یا مسیر آن اشتباه است؛ همان آدرسی را وارد کنید که با آن وارد پنل می‌شوید (با پورت و مسیر)"
        return text

    async def _request(self, method: str, path: str, *, relogin: bool = True, **kwargs) -> dict:
        try:
            resp = await self._client.request(method, self._p(path), **kwargs)
        except httpx.HTTPError as e:
            raise XUIError(f"ارتباط با پنل برقرار نشد ({e.__class__.__name__})") from e
        try:
            data = resp.json()
        except ValueError as e:
            raise XUIError(self._bad_response_error(resp.status_code)) from e

        if resp.status_code in (401, 403) and relogin:
            await self.login()
            return await self._request(method, path, relogin=False, **kwargs)

        if isinstance(data, dict) and data.get("success") is False:
            msg = str(data.get("msg") or "")
            if relogin and ("login" in msg.lower() or "session" in msg.lower() or "time out" in msg.lower()):
                await self.login()
                return await self._request(method, path, relogin=False, **kwargs)
            raise XUIError(msg or "خطای ناشناخته از پنل")
        return data

    # ---------- API ----------

    async def get_inbounds(self) -> list[dict]:
        data = await self._request("GET", "/panel/api/inbounds/list")
        obj = data.get("obj") or data.get("data") or []
        if not isinstance(obj, list):
            raise XUIError("پاسخ نامعتبر هنگام دریافت اینباندها")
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
        return await self._request("POST", f"/panel/inbounds/{int(inbound_id)}/{email}/resetTraffic")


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
