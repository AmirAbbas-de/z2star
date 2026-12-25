"""تست سازنده کانفیگ‌ها و کلاینت 3x-ui."""
import base64
import json

import pytest

from app.services.xui import (
    build_links,
    build_sub_link,
    endpoint_for,
    make_client,
    ms_to_utc_naive,
)


VLESS_REALITY_INBOUND = {
    "id": 5,
    "port": 443,
    "protocol": "vless",
    "remark": "dubai",
    "settings": json.dumps({"clients": [], "decryption": "none"}),
    "streamSettings": json.dumps(
        {
            "network": "tcp",
            "security": "reality",
            "realitySettings": {
                "show": 0,
                "dest": "yahoo.com:443",
                "serverNames": ["yahoo.com"],
                "privateKey": "PRIVATE",
                "shortIds": ["abcd1234"],
                "settings": {"publicKey": "PUBKEY123", "fingerprint": "chrome"},
            },
        }
    ),
}


def test_make_client_vless_reality_sets_flow():
    client = make_client(VLESS_REALITY_INBOUND, email="tg1o2", total_bytes=10 * 1024**3, expiry_ms=1750000000000, limit_ip=3)
    assert client["flow"] == "xtls-rprx-vision"
    assert client["email"] == "tg1o2"
    assert client["limitIp"] == 3
    assert client["totalGB"] == 10 * 1024**3
    assert len(client["subId"]) == 16


def test_vless_reality_link():
    client = {"id": "uuid-1", "email": "tg1o2", "flow": "xtls-rprx-vision"}
    links = build_links(VLESS_REALITY_INBOUND, client, "panel.example.com")
    assert len(links) == 1
    link = links[0]
    assert link.startswith("vless://uuid-1@panel.example.com:443?")
    assert "security=reality" in link
    assert "pbk=PUBKEY123" in link
    assert "sni=yahoo.com" in link
    assert "sid=abcd1234" in link
    assert "flow=xtls-rprx-vision" in link
    assert link.endswith("%23tg1o2") or "tg1o2" in link


def test_vmess_link():
    inbound = {
        "id": 2,
        "port": 8443,
        "protocol": "vmess",
        "settings": json.dumps({"clients": []}),
        "streamSettings": json.dumps({"network": "ws", "security": "tls", "wsSettings": {"path": "/ws", "headers": {"Host": "h.example.com"}}, "tlsSettings": {"serverName": "s.example.com"}}),
    }
    client = {"id": "uuid-2", "email": "tg1o3"}
    link = build_links(inbound, client, "vm.example.com")[0]
    assert link.startswith("vmess://")
    raw = base64.b64decode(link.split("vmess://", 1)[1]).decode()
    vm = json.loads(raw)
    assert vm["add"] == "vm.example.com"
    assert vm["port"] == "8443"
    assert vm["id"] == "uuid-2"
    assert vm["net"] == "ws"
    assert vm["path"] == "/ws"
    assert vm["host"] == "h.example.com"
    assert vm["tls"] == "tls"
    assert vm["sni"] == "s.example.com"


def test_trojan_link():
    inbound = {
        "id": 3,
        "port": 443,
        "protocol": "trojan",
        "settings": json.dumps({"clients": []}),
        "streamSettings": json.dumps({"network": "tcp", "security": "tls", "tlsSettings": {"serverName": "t.example.com"}}),
    }
    client = {"id": "trojan-pass", "email": "tg1o4"}
    link = build_links(inbound, client, "tro.example.com")[0]
    assert link.startswith("trojan://trojan-pass@tro.example.com:443?")
    assert "security=tls" in link
    assert "sni=t.example.com" in link


def test_external_proxy_endpoint():
    inbound = dict(VLESS_REALITY_INBOUND)
    inbound["streamSettings"] = json.dumps(
        {
            "network": "tcp",
            "security": "reality",
            "externalProxy": [{"dest": "cdn.example.com", "port": 8443}],
        }
    )
    host, port = endpoint_for(inbound, "panel.example.com")
    assert (host, port) == ("cdn.example.com", 8443)


def test_sub_link():
    assert build_sub_link("https://panel.example.com/sub/", "abcd") == "https://panel.example.com/sub/abcd"
    assert build_sub_link(None, "abcd") is None


def test_ms_to_utc_naive():
    dt = ms_to_utc_naive(1750000000000)
    assert dt.strftime("%Y-%m-%d %H:%M") == "2025-06-15 15:06"


# ---------- پشتیبانی از پیشوند مسیر پنل (web base path) ----------

import httpx  # noqa: E402

from app.services.xui import XUIPanel  # noqa: E402


class RecordingTransport(httpx.AsyncBaseTransport):
    """پنل legacy شبیه‌سازی‌شده: بدون /csrf-token؛ صفحه ورود HTML؛ APIهای JSON."""

    def __init__(self):
        self.paths = []

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        self.paths.append(request.url.path)
        path = request.url.path
        if path.endswith("/login") and request.method == "POST":
            return httpx.Response(200, json={"success": True}, headers={"set-cookie": "s=1"})
        if path.endswith("/csrf-token"):
            return httpx.Response(404, content=b"<html>not found</html>")
        if path == "/" or path.endswith("/"):
            return httpx.Response(200, content=b"<html>login page</html>", headers={"set-cookie": "s=1"})
        return httpx.Response(200, json={"success": True, "obj": []})


@pytest.mark.asyncio
async def test_base_path_prefix_is_kept():
    """وقتی پنل روی مسیر سفارشی است، مسیر باید به همه API ها اضافه شود."""
    transport = RecordingTransport()
    panel = XUIPanel("https://host.example:33382/tz5qT4hdmSuFuWSjj1/", "admin", "pw", transport=transport)
    try:
        await panel.login()
        inbounds = await panel.get_inbounds()
        assert inbounds == []
    finally:
        await panel.close()
    assert transport.paths[0] == "/tz5qT4hdmSuFuWSjj1/csrf-token"
    assert "/tz5qT4hdmSuFuWSjj1/" in transport.paths
    assert transport.paths[-2] == "/tz5qT4hdmSuFuWSjj1/login"
    assert transport.paths[-1] == "/tz5qT4hdmSuFuWSjj1/panel/api/inbounds/list"


@pytest.mark.asyncio
async def test_no_base_path():
    """آدرس معمولی بدون مسیر، مثل قبل کار می‌کند."""
    transport = RecordingTransport()
    panel = XUIPanel("https://panel.example.com:2053", "admin", "pw", transport=transport)
    try:
        await panel.login()
        await panel.get_inbounds()
    finally:
        await panel.close()
    assert transport.paths == ["/csrf-token", "/", "/login", "/panel/api/inbounds/list"]


@pytest.mark.asyncio
async def test_scheme_is_added_when_missing():
    transport = RecordingTransport()
    panel = XUIPanel("panel.example.com:2053", "admin", "pw", transport=transport)
    try:
        assert panel.base_url == "https://panel.example.com:2053"
    finally:
        await panel.close()
