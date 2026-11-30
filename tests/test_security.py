"""R16/M6 封口验收：匿名 401、跨户 403、私有链接换签名 cookie。"""
import pytest
from fastapi.testclient import TestClient

from app import archive, db, mcp_auth, scan_service
from app.api import app


@pytest.fixture()
def anon():
    with TestClient(app) as c:
        yield c


def _token(household="hh_default"):
    with db.get_conn() as conn:
        return mcp_auth.issue_token(conn, household, "pytest-security")["token"]


def _assert_no_archive_fields(resp):
    text = resp.text
    for banned in ("household", "items", "photo", "container"):
        assert banned not in text


def test_r16_five_endpoints_anonymous_401(anon):
    checks = [
        ("get", "/api/archive", None),
        ("patch", "/api/items/it_fake", {"name": "x"}),
        ("post", "/api/events", {"name": "screen_open"}),
        ("post", "/api/exports", {}),
        ("get", "/api/usage", None),
    ]
    for method, path, body in checks:
        resp = getattr(anon, method)(path, json=body) if body is not None else getattr(anon, method)(path)
        assert resp.status_code == 401, (method, path, resp.text)
        _assert_no_archive_fields(resp)


def test_r17_pages_anonymous_401(anon):
    for path in ("/", "/archive", "/usage", "/host"):
        resp = anon.get(path)
        assert resp.status_code == 401, (path, resp.text)


def test_r16_other_household_token_403(anon):
    with db.get_conn() as conn:
        archive.ensure_household(conn, name="封口别家", hid="hh_security_other")
        c = archive.create_container(conn, "hh_security_other", "封口-别家柜", "柜", room="储物间")
        item = archive.upsert_item(conn, "hh_security_other", "封口-别家钥匙", category="杂物")
        archive.add_event(conn, "hh_security_other", item["id"], "看到", c["id"], 1,
                          source="user", confidence=0.95)
        token = mcp_auth.issue_token(conn, "hh_security_other", "pytest-other")["token"]

    headers = {"Authorization": f"Bearer {token}"}
    for path in ("/api/archive?household_id=hh_default",
                 f"/api/containers/{c['id']}?household_id=hh_default",
                 "/api/usage?household_id=hh_default"):
        resp = anon.get(path, headers=headers)
        assert resp.status_code == 403, (path, resp.text)

    resp = anon.patch("/api/items/it_other_test", json={"name": "x", "household_id": "hh_default"},
                      headers=headers)
    assert resp.status_code == 403, resp.text


def test_r16_collect_link_sets_signed_cookie(anon):
    with db.get_conn() as conn:
        link = scan_service.create_collect_link(conn, "hh_default", base="http://testserver")
        token = link["token"]

    page = anon.get(f"/collect/{token}")
    assert page.status_code == 200
    cookie = page.cookies.get("nana_session")
    assert cookie and token not in cookie  # cookie 里不放 token 原文
    set_cookie = page.headers.get("set-cookie", "").lower()
    assert "httponly" in set_cookie and "samesite=lax" in set_cookie

    ok = anon.get("/api/archive")
    assert ok.status_code == 200, ok.text
    assert ok.json()["household"]["id"] == "hh_default"


def test_r16_token_login_sets_cookie_and_redirects(anon):
    token = _token()
    resp = anon.get("/auth/session", params={"token": token, "next": "/archive"}, follow_redirects=False)
    assert resp.status_code == 303
    assert resp.headers["location"] == "/archive"
    assert resp.cookies.get("nana_session")
    assert token not in resp.text

    page = anon.get("/archive")
    assert page.status_code == 200
    api = anon.get("/api/archive")
    assert api.status_code == 200


def test_r16_media_anonymous_401(anon):
    resp = anon.get("/media/photos/not-real.jpg")
    assert resp.status_code == 401
    _assert_no_archive_fields(resp)


def test_r18_private_link_token_sets_cookie(anon):
    from app import api_auth
    ticket = api_auth.make_link_token("hh_default", ttl=120)
    resp = anon.get("/archive", params={"token": ticket}, follow_redirects=False)
    assert resp.status_code == 303
    assert resp.headers["location"] == "/archive"
    assert resp.cookies.get("nana_session")
    assert anon.get("/api/archive").status_code == 200


def test_r17_r20_public_site_has_no_app_or_placeholder_links():
    import pytest
    from pathlib import Path
    html = Path(__file__).resolve().parents[1] / "website" / "index.html"
    if not html.is_file():
        pytest.skip("落地页源码不在开源仓库里，跳过这一条")
    text = html.read_text(encoding="utf-8")
    for banned in ("trycloudflare", "https://github.com", "docs/CODE_WIKI.md",
                   "assets/screen-", "真机识别", "/archive", "/collect/"):
        assert banned not in text, banned
    assert 'id="apply"' in text


def test_r18_unreachable_tunnel_falls_back_to_request_host(client, tmp_path, monkeypatch):
    """隧道挂了不该把本地调用一起堵死。

    降级成请求 Host 后，采集链接只在本机有效（手机打不开），属于可接受的退化；
    相比整个接口 503，用户至少还查得到东西、导得出档案。
    """
    from app import api, config
    tunnel = tmp_path / "tunnel_url.txt"
    tunnel.write_text("https://dead-tunnel.example.com", encoding="utf-8")
    monkeypatch.setattr(config, "PUBLIC_BASE_URL", "")
    monkeypatch.setattr(config, "BASE_URL_FILE", tunnel)
    monkeypatch.setattr(api, "_tunnel_ready", lambda _url: False)
    resp = client.post("/api/collect-links", json={})
    assert resp.status_code == 200, resp.text
    assert "dead-tunnel" not in resp.json()["collect_url"]


def test_r18_configured_base_used_even_if_probe_fails(client, monkeypatch):
    """显式配了公网地址就照用。

    本机探测不到自己的公网域名是常态（容器/云电脑里的 DNS 回环、TLS 未就绪、
    反向代理还在起），不该因此让建档整个 503。
    """
    from app import api, config
    monkeypatch.setattr(config, "PUBLIC_BASE_URL", "https://dead-domain.example.com")
    monkeypatch.setattr(api.app.state, "public_base_ready", False)
    resp = client.post("/api/scans", json={"container_name": "云电脑-域名不可达"})
    assert resp.status_code == 200, resp.text
    assert resp.json()["collect_url"].startswith("https://dead-domain.example.com/collect/")
