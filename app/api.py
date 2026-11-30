"""HTTP 入口：采集页、档案 API、导出下载、只读 MCP。"""
from __future__ import annotations

import json
import logging
import os
from html import escape
import shutil
import tempfile
import time
import urllib.error
import urllib.request
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import Body, Depends, FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles

from . import api_auth, archive, config, db, exporter, mcp_auth, mcp_server, metrics, model_pool, observability, recognition, scan_service, retrieval, usage
from . import invites
from .util import iso, new_id, now

logger = logging.getLogger(__name__)


def _probe_url(base: str) -> bool:
    if config.SKIP_PUBLIC_PROBE:
        return True
    url = base.rstrip("/") + "/health"
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "nana-startup-probe"})
        with urllib.request.urlopen(req, timeout=config.PUBLIC_PROBE_TIMEOUT) as resp:
            return 200 <= resp.status < 400
    except (urllib.error.URLError, TimeoutError, ValueError):
        return False


def _probe_public_base() -> bool:
    if not config.PUBLIC_BASE_URL:
        return True
    return _probe_url(config.PUBLIC_BASE_URL)


_TUNNEL_CACHE: dict[str, float | bool | str] = {"url": "", "at": 0.0, "ok": False}


def _tunnel_ready(url: str) -> bool:
    """quick tunnel 可能在服务启动后才拉起，按 30 秒缓存探测，不阻塞每次页面。"""
    now_ts = time.time()
    if _TUNNEL_CACHE["url"] == url and now_ts - float(_TUNNEL_CACHE["at"]) < 30:
        return bool(_TUNNEL_CACHE["ok"])
    ok = _probe_url(url)
    _TUNNEL_CACHE.update({"url": url, "at": now_ts, "ok": ok})
    return ok


@asynccontextmanager
async def lifespan(app: FastAPI):
    db.init_db()
    with db.get_conn() as conn:
        archive.ensure_household(conn)
    try:
        scan_service.cleanup_expired()
    except Exception:
        pass
    app.state.public_base_ready = _probe_public_base()
    if config.PUBLIC_BASE_URL and not app.state.public_base_ready:
        print(
            f"[nana] 提示：从本机探测 {config.PUBLIC_BASE_URL} 不可达，仍按配置生成链接；"
            "如果手机打不开，再查域名解析或反向代理。",
            flush=True,
        )
    yield


app = FastAPI(title="纳纳 Nana v0.2 Alpha", version="0.2.0", lifespan=lifespan)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"], allow_methods=["*"], allow_headers=["*"],
)
config.STATIC_DIR.mkdir(parents=True, exist_ok=True)
app.mount("/static", StaticFiles(directory=config.STATIC_DIR), name="static")


@app.exception_handler(HTTPException)
async def _http_error(request: Request, exc: HTTPException):
    """401 落在页面上时把人送去口令页，而不是甩一段 JSON 给朋友看。"""
    accept = request.headers.get("accept", "")
    path = request.url.path
    if exc.status_code == 401 and "text/html" in accept and not path.startswith("/api"):
        return RedirectResponse("/login", status_code=303)
    return JSONResponse({"detail": exc.detail}, status_code=exc.status_code)


_COVER_CACHE: dict[str, Path] = {}


def _pick_cover_frame(frames):
    """挑一格最能代表内容的封面帧：掐头去尾后，取「整幅都清楚」的一帧。

    单纯取边缘总能量容易被画面里一个极锐的局部（门铰链、金属边）带偏，
    所以把画面切成 4x4 小格，各算边缘均值，取第 30 百分位当分数：
    一帧里只有一小块清楚、其余糊掉，分数就低。
    """
    key = str(frames[0].parent)
    if key in _COVER_CACHE and _COVER_CACHE[key] in frames:
        return _COVER_CACHE[key]
    best, best_score = frames[0], -1.0
    try:
        from PIL import Image, ImageFilter, ImageStat
        lo = int(len(frames) * 0.1)
        hi = max(lo + 1, int(len(frames) * 0.9))
        for f in (frames[lo:hi] or frames):
            im = Image.open(f).convert("L")
            im.thumbnail((480, 480))
            edges = im.filter(ImageFilter.FIND_EDGES)
            w, h = edges.size
            cells = []
            for ry in range(4):
                for rx in range(4):
                    box = (rx * w // 4, ry * h // 4, (rx + 1) * w // 4, (ry + 1) * h // 4)
                    cells.append(ImageStat.Stat(edges.crop(box)).mean[0])
            cells.sort()
            score = cells[max(0, int(len(cells) * 0.3))]
            if score > best_score:
                best, best_score = f, score
    except Exception:
        best = frames[0]
    _COVER_CACHE[key] = best
    return best


def _hid(body: dict | None = None, household_id: str = "hh_default") -> str:
    """兼容旧调用：有令牌时默认落到令牌绑定户，显式不同户则 403。"""
    return api_auth.assert_household(household_id, (body or {}).get("household_id"))


def require_household(request: Request) -> str:
    with db.get_conn() as conn:
        return api_auth.request_household(conn, request)


def _scan_auth(conn, scan_id: str, household_id: str) -> dict:
    scan = scan_service.get_scan(conn, scan_id)
    if not scan:
        raise HTTPException(404, "采集会话不存在")
    if scan["household_id"] != household_id:
        raise HTTPException(403, "无权访问其他家庭的采集会话")
    return scan


def _page_auth(request: Request, token: str | None = None) -> str | None:
    """页面级鉴权：带 ?token= 时换成 cookie 并提示重定向。"""
    with db.get_conn() as conn:
        if token:
            row = mcp_auth.resolve_token(conn, token)
            if row:
                return row["household_id"]
            hid = api_auth.verify_link_token(token)
            if not hid:
                raise HTTPException(401, "链接无效或已过期")
            return hid
        return api_auth.request_household(conn, request)


def _set_cookie_redirect(url: str, request: Request, household_id: str) -> RedirectResponse:
    target = url if url.startswith("/") and not url.startswith("//") else "/"
    resp = RedirectResponse(target, status_code=303)
    api_auth.set_session_cookie(resp, request, household_id)
    return resp


@app.get("/")
def home_page(request: Request, token: str | None = None):
    hid = _page_auth(request, token)
    if token:
        return _set_cookie_redirect("/", request, hid)
    return FileResponse(config.STATIC_DIR / "home.html", headers={"Cache-Control": "no-cache"})


@app.get("/usage")
def usage_page(request: Request, token: str | None = None):
    hid = _page_auth(request, token)
    if token:
        return _set_cookie_redirect("/usage", request, hid)
    return FileResponse(config.STATIC_DIR / "usage.html", headers={"Cache-Control": "no-cache"})


@app.get("/archive")
def archive_page(request: Request, token: str | None = None, container: str | None = None):
    hid = _page_auth(request, token)
    if token:
        suffix = f"?container={container}" if container else ""
        return _set_cookie_redirect("/archive" + suffix, request, hid)
    return FileResponse(config.STATIC_DIR / "archive.html", headers={"Cache-Control": "no-cache"})


@app.get("/container/{container_id}")
def container_page(container_id: str, request: Request, token: str | None = None):
    hid = _page_auth(request, token)
    if token:
        return _set_cookie_redirect(f"/container/{container_id}", request, hid)
    return FileResponse(config.STATIC_DIR / "container.html", headers={"Cache-Control": "no-cache"})


@app.get("/host")
def host_page(request: Request, token: str | None = None):
    """宿主对话内的卡片与对话流预览；真实宿主里由 Agent 渲染同一套卡。"""
    hid = _page_auth(request, token)
    if token:
        return _set_cookie_redirect("/host", request, hid)
    return FileResponse(config.STATIC_DIR / "host.html", headers={"Cache-Control": "no-cache"})


def _gate_html(title: str, lead: str, fields: str, action: str, note: str = "",
               error: str = "", status: int = 200, cta: str = "进去",
               step: int | None = None) -> HTMLResponse:
    """邀请/登录那一页：不设密码，只用「名字 + 码」。纸签体系，不引外部样式。"""
    err = f"<div class='err'>{error}</div>" if error else ""
    body = f"""<!doctype html><html lang="zh-CN"><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{title} · 纳纳</title>
<style>
  :root{{--paper:#F3EDE1;--card:#FBF7EF;--ink:#211E1A;--muted:#5C5548;--line:#D9CEBC;--clay:#A9502F}}
  *{{box-sizing:border-box}}
  body{{margin:0;background:var(--paper);color:var(--ink);padding:0 20px;
    font:16px/1.7 -apple-system,"PingFang SC",sans-serif;-webkit-font-smoothing:antialiased}}
  .wrap{{max-width:430px;margin:0 auto;padding-top:56px}}
  .brand{{display:flex;align-items:center;gap:10px;margin-bottom:34px}}
  .brand img{{width:30px;height:30px;border-radius:50%;flex:none}}
  .brand b{{font:600 18px/1 "Songti SC","Noto Serif SC",serif;letter-spacing:.16em}}
  h1{{font:500 26px/1.35 "Songti SC","Noto Serif SC",serif;margin:0 0 10px;padding:0}}
  .lead{{color:var(--muted);font-size:16px;line-height:1.8;margin:0 0 26px}}
  form{{background:var(--card);border:1px solid var(--line);border-radius:2px;padding:20px}}
  label{{display:block;font-size:14px;color:var(--muted);margin:0 0 6px}}
  input{{width:100%;height:50px;padding:0 14px;font:16px/1.4 inherit;color:var(--ink);
    background:#fff;border:1px solid var(--line);border-radius:4px;margin-bottom:16px}}
  input:focus{{outline:none;border-color:var(--clay)}}
  button{{width:100%;height:52px;border:0;border-radius:4px;background:var(--clay);color:#FBF7EF;
    font:16px/1 inherit;cursor:pointer}}
  .err{{margin:0 0 14px;padding:10px 12px;background:#F4E4DF;border:1px solid #DDBCB4;
    border-radius:4px;color:#93453A;font-size:14px}}
  .note{{margin-top:20px;font-size:13px;color:var(--muted);line-height:1.9}}
  .foot{{margin-top:26px;font-size:13px;color:var(--muted)}}
</style>
<div class="wrap">
  <div class="brand">
    <img src="/static/brand/logo-96.png" alt="纳纳" width="30" height="30"
         style="border-radius:50%;display:block">
    <b>纳纳</b>
  </div>
  {_steps_html(step) if step else ""}
  <h1>{title}</h1>
  <p class="lead">{lead}</p>
  {err}
  <form method="post" action="{action}">
    {fields}
    <button type="submit">{cta}</button>
  </form>
  <p class="note">{note}</p>
  <p class="foot">不设密码：名字加码就是你的门牌，不用记密码，也不用担心密码泄露。</p>
</div></html>"""
    return HTMLResponse(body, status_code=status)


def _dead_code() -> HTMLResponse:
    return HTMLResponse(
        "<!doctype html><meta charset='utf-8'><meta name='viewport' content='width=device-width,initial-scale=1'>"
        "<body style=\"font:17px/1.8 -apple-system,PingFang SC;padding:48px 24px;color:#211E1A;background:#F3EDE1\">"
        "<div style='font-size:22px;margin-bottom:12px'>这个邀请码用不了了</div>"
        "<div style='color:#5C5548'>可能已经被别人领走、过期了，或者被撤回。让发码的人再发一个就行。</div>"
        "</body>", status_code=410)


def _name_field(label: str = "你的名字", value: str = "",
                placeholder: str = "写个你们家认得出的名字") -> str:
    return (f"<label for='uname'>{label}</label>"
            f"<input id='uname' name='username' value='{escape(value)}' "
            f"placeholder='{escape(placeholder)}' autocomplete='nickname' required maxlength='24'>")


@app.get("/i/{code}")
def invite_entry(code: str, request: Request):
    """邀请链接：先报名字，再进屋。一码只能被一个人领一次，之后名字+码就是登录凭证。"""
    with db.get_conn() as conn:
        info = invites.peek(conn, code)
        if info and info["state"] == "claimed":
            try:
                got = api_auth.request_household(conn, request)
            except HTTPException:
                got = None
            if got and got == conn.execute("SELECT household_id FROM invites WHERE code = ?",
                                           (code.strip().upper(),)).fetchone()["household_id"]:
                return _set_cookie_redirect("/", request, got)
    if not info:
        return _dead_code()
    if info["state"] == "open":
        return _gate_html(
            "先给自己起个名字",
            "这一格一格的家是你的，名字只用来做登录，不对外显示。",
            _name_field(),
            f"/i/{info['code']}",
            note="这个邀请码只能领一次。领完之后，用「名字 + 这个码」就能回到自己的家。",
            cta="用这个名字进去",
            step=2,
        )
    return _gate_html(
        f"这个码已经被「{escape(info['username'])}」领走了",
        "如果你就是本人，输一下当时起的名字就能进去；不是本人，说明这个码不该到你手上。",
        _name_field("你当时起的名字"),
        f"/i/{info['code']}",
        cta="是我，进去",
        step=2,
    )


@app.post("/i/{code}")
async def invite_claim(code: str, request: Request):
    form = await request.form()
    username = str(form.get("username") or "")
    with db.get_conn() as conn:
        result = invites.claim(conn, code, username)
    if not result:
        return _dead_code()
    if result.get("error") == "expired":
        return _dead_code()
    if result.get("error") == "name_mismatch":
        return _gate_html(
            "名字不对",
            "这个码已经被别人领走了，名字对不上就进不去。",
            _name_field("你当时起的名字", username),
            f"/i/{code.strip().upper()}",
            error="名字和领码时记下的不一致。想不起来就问发码的人。",
            status=400, step=2,
        )
    return _set_cookie_redirect("/", request, result["household_id"])


@app.get("/login")
def login_page(request: Request, code: str | None = None):
    fields = (_name_field("你的名字")
              + "<label for='icode'>邀请码</label>"
              + f"<input id='icode' name='code' value='{escape(code or '')}' "
                "placeholder='NANA-XXXXXX' autocomplete='off' required>")
    return _gate_html("进门", "名字 + 当初发给你的邀请码。没有密码这一步。",
                      fields, "/login",
                      note="换设备、清了浏览器，都还是用这两样进来。",
                      step=2)


@app.post("/login")
async def login_submit(request: Request):
    form = await request.form()
    username = str(form.get("username") or "")
    code = str(form.get("code") or "").strip().upper()
    with db.get_conn() as conn:
        result = invites.claim(conn, code, username)
    if not result:
        return _dead_code()
    if result.get("error") == "expired":
        return _dead_code()
    if result.get("error") == "name_mismatch":
        fields = (_name_field("你的名字", username)
                  + "<label for='icode'>邀请码</label>"
                  + f"<input id='icode' name='code' value='{escape(code)}' required>")
        return _gate_html("名字和这个码对不上", "再确认一下当初起名字的写法。",
                          fields, "/login", error="名字和领码时记下的不一致。", status=400, step=2)
    return _set_cookie_redirect("/", request, result["household_id"])


# ---------- 自助领码：朋友在主页点进来，自己拿一条，不用人守 ----------


_JOIN_STEPS = ("领码", "进屋", "拍一格")


def _steps_html(current: int) -> str:
    """内测流程的进度条：1 领码 → 2 进屋 → 3 拍一格。current 从 1 开始。"""
    cells = []
    for i, label in enumerate(_JOIN_STEPS, start=1):
        if i < current:
            bar, color, weight = "#4E6754", "#5C5548", 400
        elif i == current:
            bar, color, weight = "#A9502F", "#211E1A", 600
        else:
            bar, color, weight = "#D9CEBC", "#8A8172", 400
        cells.append(
            f"<div style='flex:1'>"
            f"<div style='height:3px;background:{bar}'></div>"
            f"<div style='font-size:12px;color:{color};font-weight:{weight};margin-top:7px;"
            f"letter-spacing:.04em'>{i}　{label}</div></div>"
        )
    return f"<div style='display:flex;gap:10px;align-items:flex-start;margin:0 0 24px'>{''.join(cells)}</div>"

_JOIN_ERRORS = {
    "name_required": "名字得写一个，随便写个你们家认得出的就行。",
    "duplicate": "这个名字已经领过一条码了。用那条码在「登录」页进去就行；要再测一户，换个名字。",
    "rate_limited": "同一个网络 30 分钟内只能领一条。过一会儿再来，或者扫主页上的名片码找我。",
    "daily_full": "今天这一批已经发完了，明天再来；着急就扫主页的名片码找我，我手上还有几条。",
    "total_full": "这一批内测码已经发完了，等下一批开。",
}


def _join_form(remaining: int, error: str = "") -> HTMLResponse:
    lead = (f"今天还能领 <b>{remaining}</b> 条。写完名字就给你一条：一码一人，30 天，"
            "不用等我回复，也不用加好友。")
    return _gate_html(
        "领一条内测码",
        lead,
        _name_field("给这户起个名字（小区名、家的小名都行）", "",
                    "比如：阳光里 3 栋 / 我的小窝 / 阿 May 家"),
        "/join",
        note="这个码只能领一次，之后用「名字 + 码」回自己的家。已经领过码的，去 <a href='/login' "
             "style='color:#A9502F'>登录</a>。",
        error=error,
        cta="领码，30 秒",
        step=1,
    )


def _join_result(code: str, days: int, direct: bool = True) -> HTMLResponse:
    enter = "/" if direct else f"/i/{code}"
    go_text = "进屋，开始拍第一格 →" if direct else "用这条码进屋 →"
    other = ("" if not direct else
             f"<p class='note'>在别的手机打开？去 <a href='/login' style='color:#A9502F'>登录</a>，"
             f"填名字和 {code}。</p>")
    return HTMLResponse(f"""<!doctype html><html lang="zh-CN"><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>码在这里 · 纳纳</title>
<style>
  :root{{--paper:#F3EDE1;--card:#FBF7EF;--ink:#211E1A;--muted:#5C5548;--line:#D9CEBC;--clay:#A9502F}}
  *{{box-sizing:border-box}}
  body{{margin:0;background:var(--paper);color:var(--ink);padding:0 20px;
    font:16px/1.7 -apple-system,"PingFang SC",sans-serif;-webkit-font-smoothing:antialiased}}
  .wrap{{max-width:430px;margin:0 auto;padding-top:56px}}
  h1{{font:500 26px/1.35 "Songti SC","Noto Serif SC",serif;margin:0 0 10px}}
  .lead{{color:var(--muted);margin:0 0 22px}}
  .ticket{{background:var(--card);border:1px solid var(--line);border-radius:2px;padding:24px;text-align:center}}
  .code{{font:500 30px/1.2 "Menlo","SF Mono",monospace;letter-spacing:.06em;margin:4px 0 10px;color:var(--ink)}}
  .tiny{{font-size:13px;color:var(--muted);line-height:1.9}}
  .copy{{margin-top:14px;display:inline-block;border:1px solid var(--line);background:#fff;
    border-radius:4px;padding:9px 16px;font-size:14px;cursor:pointer;color:var(--ink)}}
  .go{{display:block;margin:18px 0 0;height:52px;line-height:52px;text-align:center;text-decoration:none;
    background:var(--clay);color:#FBF7EF;border-radius:4px;font-size:16px}}
  .note{{margin-top:18px;font-size:13px;color:var(--muted);line-height:1.9}}
  .foot{{margin:22px 0 40px;font-size:13px;color:var(--muted)}}
</style>
<div class="wrap">
  <div style="display:flex;align-items:center;gap:10px;margin:0 0 28px">
    <img src="/static/brand/logo-96.png" alt="纳纳" width="30" height="30" style="border-radius:50%;display:block">
    <span style="font:600 18px/1 'Songti SC',serif;letter-spacing:.16em">纳纳</span>
  </div>
  {_steps_html(2)}
  <h1>这是你的码，先存下来</h1>
  <p class="lead">一码一人，{days} 天有效。丢了就用「名字 + 这串码」再登一次，不用复制家里数据。</p>
  <div class="ticket">
    <div class="tiny">纳纳 · 内测邀请码</div>
    <div class="code" id="code">{code}</div>
    <button class="copy" id="copyBtn">复制这个码</button>
    <a class="go" href="{enter}">{go_text}</a>
  </div>
  {other}
  <p class="note">进去之后第一件事：拍最乱的那一格，90 秒。不用整理，也不用挪东西。<br>
  换手机、清了浏览器，都还是用「名字 + 码」回来。</p>
  <p class="foot">这个页面可以关掉，码已经发到你手上了。</p>
</div>
<script>
  document.getElementById('copyBtn').addEventListener('click', async () => {{
    const t = document.getElementById('code').textContent.trim();
    try {{ await navigator.clipboard.writeText(t); document.getElementById('copyBtn').textContent = '已复制'; }}
    catch (e) {{
      const r = document.createRange(); r.selectNodeContents(document.getElementById('code'));
      const s = getSelection(); s.removeAllRanges(); s.addRange(r);
      document.execCommand('copy'); document.getElementById('copyBtn').textContent = '已复制';
    }}
  }});
</script>
</html>""")


def _client_ip(request: Request) -> str:
    fwd = request.headers.get("x-forwarded-for") or ""
    if fwd:
        return fwd.split(",")[0].strip()
    return request.client.host if request.client else ""


@app.get("/join")
def join_page():
    with db.get_conn() as conn:
        st = invites.self_stats(conn)
    return _join_form(st["remaining_today"])


@app.post("/join")
async def join_submit(request: Request):
    form = await request.form()
    name = str(form.get("username") or "")
    with db.get_conn() as conn:
        result = invites.self_issue(conn, name, ip=_client_ip(request))
        if result["ok"]:
            invites.claim(conn, result["code"], name)
            resp = _join_result(result["code"], result["days"], direct=True)
            api_auth.set_session_cookie(resp, request, result["household_id"])
            return resp
        st = invites.self_stats(conn)
    err = _JOIN_ERRORS.get(result.get("error"), "刚才没发出去，再试一次。")
    return _gate_html(
        "这次没发成",
        "码没发出去，原因写在下面。",
        _name_field("换个名字再试", name),
        "/join",
        note="实在领不到就扫主页上的名片码找我，我人工给你一条。",
        error=err,
        status=400,
        cta="再试一次",
        step=1,
    )


@app.get("/api/invite/stats")
def invite_stats(auth: str = Depends(require_household)):
    with db.get_conn() as conn:
        return invites.self_stats(conn)


@app.get("/invites")
def invites_page(request: Request):
    """主人看的台账：谁领了、领了几个、还剩几个。"""
    _page_auth(request)
    with db.get_conn() as conn:
        st = invites.self_stats(conn)
    rows = "".join(
        f"<tr><td class='mono'>{escape(r['code'])}</td><td>{escape(r['label'] or '')}</td>"
        f"<td>{'已领' if r['username'] else '待领'}</td>"
        f"<td class='mono'>{escape((r['created_at'] or '')[5:16].replace('T', ' '))}</td></tr>"
        for r in st["recent"]
    ) or "<tr><td colspan='4' class='empty'>还没人自助领码</td></tr>"
    return HTMLResponse(f"""<!doctype html><html lang="zh-CN"><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>内测码台账 · 纳纳</title>
<style>
  :root{{--paper:#F3EDE1;--card:#FBF7EF;--ink:#211E1A;--muted:#5C5548;--line:#D9CEBC;--clay:#A9502F}}
  body{{margin:0;background:var(--paper);color:var(--ink);padding:40px 20px 80px;
    font:16px/1.7 -apple-system,"PingFang SC",sans-serif}}
  .wrap{{max-width:720px;margin:0 auto}}
  h1{{font:500 24px/1.4 "Songti SC",serif;margin:0 0 18px}}
  .stats{{display:flex;flex-wrap:wrap;gap:10px;margin-bottom:22px}}
  .stat{{background:var(--card);border:1px solid var(--line);border-radius:2px;padding:12px 18px;min-width:120px}}
  .stat b{{display:block;font:500 24px/1.2 "Menlo",monospace}}
  .stat span{{font-size:12px;color:var(--muted)}}
  table{{width:100%;border-collapse:collapse;background:var(--card);border:1px solid var(--line)}}
  th,td{{text-align:left;padding:10px 12px;border-bottom:1px solid var(--line);font-size:14px}}
  th{{color:var(--muted);font-weight:400;font-size:12px;letter-spacing:.08em}}
  .mono{{font-family:"Menlo",monospace;font-size:13px}}
  .empty{{color:var(--muted);text-align:center;padding:24px}}
  .foot{{margin-top:18px;font-size:13px;color:var(--muted);line-height:1.9}}
</style>
<div class="wrap">
  <h1>内测码台账</h1>
  <div class="stats">
    <div class="stat"><b>{st['issued']}</b><span>累计自助发出</span></div>
    <div class="stat"><b>{st['claimed']}</b><span>已被领走</span></div>
    <div class="stat"><b>{st['unclaimed']}</b><span>发出但没用</span></div>
    <div class="stat"><b>{st['today']} / {st['daily_cap']}</b><span>今天已发 / 上限</span></div>
    <div class="stat"><b>{st['remaining_total']}</b><span>这一批还剩</span></div>
  </div>
  <table><thead><tr><th>码</th><th>名字</th><th>状态</th><th>发出时间</th></tr></thead><tbody>{rows}</tbody></table>
  <p class="foot">只统计主页自助领的码；机器人私聊发的、手动签发的不在这里。
  额度在 <span class="mono">app/invites.py</span> 顶部：SELF_DAILY_CAP / SELF_TOTAL_CAP。</p>
</div></html>""")


@app.get("/keys")
def keys_page_closed():
    return HTMLResponse("<meta charset='utf-8'><div style=\"font:16px/1.9 -apple-system;padding:40px 24px\">"
                        "这个功能先关了。<br>内测阶段先把信任链做稳，key 的事以后再说。<br>"
                        "<a href='/' style='color:#A9502F'>‹ 回纳纳</a></div>")

@app.get("/keys_open")
def keys_page(request: Request):
    _page_auth(request)
    return FileResponse(config.STATIC_DIR / "keys.html", headers={"Cache-Control": "no-cache"})


_CONNECT_HTML = """<!doctype html>
<html lang="zh-CN"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>装进豆包 · 纳纳</title>
<style>
  :root{--paper:#F3EDE1;--card:#FBF7EF;--ink:#211E1A;--muted:#5C5548;--line:#D9CEBC;--clay:#A9502F}
  *{box-sizing:border-box}
  body{margin:0;background:var(--paper);color:var(--ink);
       font:16px/1.75 -apple-system,"Songti SC","Noto Serif SC",serif;padding:28px 20px 60px}
  .wrap{max-width:680px;margin:0 auto}
  h1{font-size:26px;margin:0 0 8px;font-weight:500}
  .sub{color:var(--muted);font-size:14px;margin:0 0 26px}
  .back{display:inline-block;margin-bottom:22px;color:var(--clay);text-decoration:none;font-size:14px}
  h2{font-size:17px;font-weight:600;margin:34px 0 10px}
  p{font-size:14.5px;color:var(--muted);margin:0 0 12px}
  pre{background:var(--card);border:1px solid var(--line);border-radius:2px;
      padding:14px 16px;overflow:auto;font:13px/1.7 ui-monospace,Menlo,monospace;white-space:pre-wrap;word-break:break-all}
  button{font:15px/1 -apple-system,sans-serif;background:var(--clay);color:#fff;border:0;
         border-radius:4px;padding:12px 20px;cursor:pointer}
  button.ghost{background:transparent;color:var(--clay);border:1px solid var(--clay);margin-left:8px}
  .hint{font-size:13px;color:var(--muted);border-left:2px solid var(--line);padding-left:12px;margin:14px 0}
  .hint b{color:var(--ink)}
  .demo{background:var(--card);border:1px solid var(--line);border-left:3px solid var(--clay);
        border-radius:2px;padding:14px 16px;margin:0 0 24px;font-size:14px;line-height:1.8;color:var(--ink)}
  .demo b{color:var(--clay);font-weight:500}
  ol{font-size:14.5px;color:var(--muted);padding-left:20px}
  ol li{margin-bottom:8px}
  .done{color:#4E6754}
</style>
<div class="wrap">
  <a class="back" href="/">‹ 回纳纳</a>
  <h1>装进豆包</h1>
  <p class="sub">纳纳以 MCP「插件」的形式接进豆包工作。装好之后，在对话框里问「充电线在哪」，它自己来查。</p>

  <div class="demo"><b>装好后</b>你在豆包里问「护照在哪」，它答：书房 · 书柜第 2 层 · 11 月 21 日扫过 · 较可信 0.84</div>

  <div id="stage">
    <button id="gen">生成我的接入码</button>
    <p class="hint"><b>接入码等于你家钥匙</b>：拿到后只贴进豆包的插件设置里，别发群里、别截图。</p>
  </div>
  <div id="out" hidden></div>

  <div class="hint" id="fallback" hidden>
    生成成功。刷新本页不会重复出现——需要新码，再点一次就行（旧码仍然可用）。
  </div>
</div>
<script>
const out = document.getElementById('out');
async function generateToken() {
  const btn = document.getElementById('gen');
  btn.disabled = true; btn.textContent = '正在生成…';
  try {
    const r = await fetch('/api/connect/token', {method:'POST'});
    const d = await r.json();
    if (!r.ok) throw new Error(d.detail || '生成失败');
    try { localStorage.setItem('nana_connect_ready', '1'); } catch (e) {}
    document.getElementById('stage').hidden = true;
    out.hidden = false;
    out.innerHTML = `
      <h2>最省事 · 让豆包自己建</h2>
      <p>复制下面这段话，切到豆包工作，新开一个对话粘贴发送。它会自己新建插件，建完直接问一句验证。</p>
      <pre id="say">${d.sentence}</pre>
      <button id="copySay">复制这段话，去豆包粘贴</button>

      <h2>或者手动填（约 2 分钟）</h2>
      <ol>
        <li>豆包工作客户端 → 左侧「插件·技能·伙伴」→ 插件页右上角「+ 添加」</li>
        <li>点「新建自定义连接器」</li>
        <li>服务器名称：<b>纳纳</b>；传输类型：<b>HTTP</b></li>
        <li>服务器 URL：<b>${d.url}</b></li>
        <li>自定义 Headers 点「+ 添加」：名称 <b>Authorization</b>，值 <b>Bearer ${d.token}</b></li>
        <li>保存，然后新开一个对话</li>
      </ol>

      <h2>验一下</h2>
      <p>新开一个对话（旧对话不会自动挂上新插件），发一句：<b>充电线在哪？</b><br>
      它应该先问你家哪一格，或直接给出位置 + 可信度。没反应就是前缀漏了 <code>Bearer</code> 后面的空格，或者插件开关没打开。</p>

      <h2>给其他客户端用的 JSON</h2>
      <pre id="js">${d.json}</pre>
      <button class="ghost" onclick="navigator.clipboard.writeText(document.getElementById('js').innerText)">复制 JSON</button>

      <h2>让它按固定套路答</h2>
      <p class="hint">插件负责读数据，技能负责做法——想让豆包先问房间、再报层数、最后给可信度，把这段存成自定义技能。</p>
      <pre>${d.skill}</pre>
      <button class="ghost" onclick="navigator.clipboard.writeText(this.previousElementSibling.innerText)">复制技能说明</button>
      <p><button class="ghost" onclick="generateToken()">旧码丢了？再生成一个</button></p>
    `;
    document.getElementById('copySay').onclick = () =>
      navigator.clipboard.writeText(document.getElementById('say').innerText);
    btn.disabled = false;
    document.getElementById('fallback').hidden = false;
  } catch (e) {
    btn.disabled = false; btn.textContent = '重新生成';
    alert('生成失败：' + e.message);
  }
}
document.getElementById('gen').onclick = generateToken;
</script>
</html>"""


@app.get("/connect")
def connect_page(request: Request, auth: str = Depends(require_household)):
    return HTMLResponse(_CONNECT_HTML, headers={"Cache-Control": "no-cache"})


@app.post("/api/connect/token")
def connect_token(request: Request, auth: str = Depends(require_household)):
    """给这一户签发一个 MCP 令牌，并把「发给豆包的一段话」拼好。"""
    with db.get_conn() as conn:
        t = mcp_auth.issue_token(conn, auth, "豆包插件")
        row = conn.execute("SELECT name FROM households WHERE id = ?", (auth,)).fetchone()
    name = (row["name"] if row and row["name"] else "我家")
    base = str(request.base_url).rstrip("/")
    mcp_url = f"{base}/mcp"
    token = t["token"]
    sentence = (
        f"帮我在豆包工作里新建一个自定义插件（连接器），名字叫「纳纳」，"
        f"传输类型选 HTTP，服务器 URL 填 {mcp_url}，"
        f"再在自定义 Headers 里加一条：名称 Authorization，值填 «Bearer {token}»"
        f"（Bearer 后面有一个空格）。建好以后确认能用：新开一个对话，问我「充电线在哪」，把查到的结果念给我。"
    )
    snippet = {
        "mcpServers": {
            "nana": {
                "type": "http",
                "url": mcp_url,
                "headers": {"Authorization": f"Bearer {token}"},
            }
        }
    }
    skill = (
        f"# 纳纳查物技能\n\n"
        f"当用户问「某样东西在哪」时，先用纳纳插件（MCP `nana`）里的查询工具查 {name} 的档案，"
        f"再按这个格式回答：\n\n"
        f"1. 位置：房间 › 柜子 › 第几层\n"
        f"2. 时间：最后一次记录是什么时候\n"
        f"3. 可信度：高 / 中 / 低（工具会返回置信度，直接映射，不美化）\n\n"
        f"规矩：\n"
        f"· 说「大概在哪儿」，不承诺精确位置；置信度低就明说可能记错\n"
        f"· 查不到就说查不到，不猜；给最近的几条记录让用户自己认\n"
        f"· 不编造件数、不编造层数\n"
    )
    return {
        "url": mcp_url,
        "token": token,
        "sentence": sentence,
        "json": json.dumps(snippet, ensure_ascii=False, indent=2),
        "skill": skill,
        "household": name,
    }


def _mask(key: str) -> str:
    if not key:
        return ""
    return key[:6] + "…" + key[-4:] if len(key) > 12 else key[:2] + "…"


@app.get("/api/keys_open")
def keys_list(auth: str = Depends(require_household)):
    """这一户能用哪些模型、key 是自己的还是主人的。"""
    pool = model_pool.load()
    out = []
    with db.get_conn() as conn:
        for c in pool["candidates"]:
            own = model_pool.household_key(conn, auth, c["id"])
            env_key = os.environ.get(c.get("api_key_env", ""), "")
            out.append({
                "id": c["id"],
                "label": c.get("label", c["id"]),
                "model": c["model"],
                "price_in": c.get("price_in", 0),
                "price_out": c.get("price_out", 0),
                "byok": bool(own),
                "masked": _mask(own or env_key),
                "available": bool(own or env_key),
                "enabled": bool(c.get("enabled", True)),
                "is_primary": c["id"] == pool.get("primary"),
            })
    return {"models": out}


@app.post("/api/keys_open")
def keys_save(body: dict = Body(...), auth: str = Depends(require_household)):
    model_id = str(body.get("model_id") or "").strip()
    api_key = str(body.get("api_key") or "").strip()
    if not model_id or len(api_key) < 12:
        raise HTTPException(400, "key 太短或没选模型")
    with db.get_conn() as conn:
        conn.execute(
            "INSERT INTO household_keys (household_id, model_id, api_key, created_at) VALUES (?, ?, ?, ?)"
            " ON CONFLICT(household_id, model_id) DO UPDATE SET api_key = excluded.api_key, created_at = excluded.created_at",
            (auth, model_id, api_key, iso()),
        )
    return {"ok": True, "model_id": model_id}


@app.delete("/api/keys_open/{model_id}")
def keys_delete(model_id: str, auth: str = Depends(require_household)):
    with db.get_conn() as conn:
        conn.execute("DELETE FROM household_keys WHERE household_id = ? AND model_id = ?", (auth, model_id))
    return {"ok": True}


@app.get("/api/invites")
def invite_list(auth: str = Depends(require_household)):
    with db.get_conn() as conn:
        return invites.listing(conn)


@app.post("/api/invites")
def invite_new(body: dict = Body(...), auth: str = Depends(require_household)):
    label = str(body.get("label") or "朋友").strip()[:20]
    days = int(body.get("days") or 14)
    uses = int(body.get("uses") or 1)
    with db.get_conn() as conn:
        return invites.create(conn, label, days=days, uses=uses)


@app.get("/auth/session")
def auth_session(request: Request, token: str, next: str = "/archive"):
    """把 MCP token 换成 HttpOnly 签名 cookie，然后回到站内页面。"""
    hid = _page_auth(request, token)
    return _set_cookie_redirect(next, request, hid)


@app.get("/api/usage")
def usage_summary(days: int = 30, household_id: str | None = None,
                  auth: str = Depends(require_household)):
    hid = api_auth.assert_household(auth, household_id)
    with db.get_conn() as conn:
        return usage.summary(conn, days=days, household_id=hid)


@app.get("/api/usage.csv")
def usage_csv(days: int = 30, auth: str = Depends(require_household)):
    with db.get_conn() as conn:
        data = usage.csv_bytes(conn, days=days, household_id=auth)
    return Response(data, media_type="text/csv; charset=utf-8",
                    headers={"Content-Disposition": 'attachment; filename="nana-usage.csv"'})


@app.get("/health")
def health():
    """公开存活探针：不含户名、档案或 token。"""
    return {
        "ok": True,
        "app": "nana",
        "version": "0.2.0",
        "vision_provider": config.VISION_PROVIDER,
        "time": now().isoformat(),
    }


@app.get("/api/grid-presets")
def grid_presets():
    return {
        "presets": archive.GRID_PRESETS,
        "container_types": archive.CONTAINER_TYPES,
        "scan_seconds": config.SCAN_SECONDS,
        "prompts": [
            {"at": 0, "text": "打开柜门"},
            {"at": 15, "text": "从最上层开始"},
            {"at": 35, "text": "慢一点"},
            {"at": 60, "text": "换下一层"},
            {"at": 85, "text": "可以结束了"},
        ],
    }


@app.get("/api/archive")
def archive_overview(household_id: str | None = None, auth: str = Depends(require_household)):
    hid = api_auth.assert_household(auth, household_id)
    with db.get_conn() as conn:
        household = archive.get_household(conn, hid)
        rooms = archive.list_rooms(conn, hid)
        containers = archive.list_containers(conn, hid)
        for c in containers:
            c["cover_url"] = _cover_of(conn, c["id"]) if c.get("last_scan_at") else None
        items = [archive.snapshot(conn, i) for i in archive.list_items(conn, hid)]
        for it in items:
            it["photo_url"] = f"/media/photos/{it['id']}.jpg" if it.get("photo") and Path(it["photo"]).exists() else None
    return {
        "household": household,
        "rooms": rooms,
        "containers": containers,
        "items": items,
        "counts": {"rooms": len(rooms), "containers": len(containers),
                   "items": len(items), "removed": sum(1 for i in items if i["state"] == "已移除")},
    }


def _cover_of(conn, container_id: str) -> str | None:
    """这一格的封面：最近一次已确认扫描里最「像整格」的一帧（有缓存，列表页复用）。"""
    row = conn.execute(
        "SELECT frame_dir FROM scans WHERE container_id = ? AND status = 'confirmed'"
        " ORDER BY confirmed_at DESC LIMIT 1",
        (container_id,),
    ).fetchone()
    if not row or not row["frame_dir"]:
        return None
    frames = sorted((Path(row["frame_dir"]) / "frames").glob("*.jpg"))
    if not frames:
        return None
    return scan_service.public_media(str(_pick_cover_frame(frames)))


@app.get("/api/containers/{container_id}")
def container_detail(container_id: str, household_id: str | None = None,
                     auth: str = Depends(require_household)):
    hid = api_auth.assert_household(auth, household_id)
    with db.get_conn() as conn:
        container = archive.container_view(conn, container_id)
        if not container or container["household_id"] != hid or container.get("archived_at"):
            raise HTTPException(404, "格子不存在")
        items = archive.container_items(conn, container_id)
        for it in items:
            it["photo_url"] = f"/media/photos/{it['id']}.jpg" if it.get("photo") and Path(it["photo"]).exists() else None
        # 这一格的照片：取最近一次已确认扫描的一张中间帧，只在格级出现一次
        container["cover_url"] = _cover_of(conn, container_id)
        return {
            "container": container,
            "items": items,
            "rooms": archive.list_rooms(conn, hid),
            "types": archive.CONTAINER_TYPES,
            "counts": {"items": len(items)},
        }


@app.patch("/api/containers/{container_id}")
def edit_container(container_id: str, body: dict = Body(...),
                   auth: str = Depends(require_household)):
    with db.get_conn() as conn:
        try:
            container = archive.update_container(
                conn, _hid(body, auth), container_id,
                name=body.get("name"), ctype=body.get("type"),
                room=body.get("room"), hint=body.get("hint"),
            )
            return {"status": "updated", "container": container}
        except KeyError:
            raise HTTPException(404, "格子不存在")
        except ValueError as exc:
            raise HTTPException(400, str(exc))


@app.patch("/api/items/{item_id}")
def edit_item(item_id: str, body: dict = Body(...), auth: str = Depends(require_household)):
    """R3：改名（≤12 字）/ 换层 / 标记不在了；每次编辑写一条人工事件。"""
    hid = _hid(body, auth)
    with db.get_conn() as conn:
        try:
            return archive.edit_item(
                conn, hid, item_id,
                name=body.get("name"),
                container_id=body.get("container_id"),
                layer=body.get("layer"),
                state=body.get("state"),
                source=body.get("source") or "manual",
            )
        except KeyError:
            raise HTTPException(404, "物品不存在")
        except ValueError as exc:
            raise HTTPException(400, str(exc))


@app.delete("/api/containers/{container_id}")
def delete_container(container_id: str, confirm: bool = False, household_id: str | None = None,
                     auth: str = Depends(require_household)):
    """R2：档案页删除整格；需要 confirm=true。"""
    hid = api_auth.assert_household(auth, household_id)
    if not confirm:
        raise HTTPException(400, "删除整格需要 confirm=true")
    with db.get_conn() as conn:
        try:
            return archive.delete_container(conn, hid, container_id)
        except KeyError:
            raise HTTPException(404, "容器不存在")


@app.post("/api/events")
def record_events(body: dict = Body(...), auth: str = Depends(require_household)):
    """R9：前端批量上报十事件；白名单过滤，不存原文/原图。"""
    events = body.get("events") if isinstance(body.get("events"), list) else [body]
    with db.get_conn() as conn:
        return observability.record_events(conn, events, hid=_hid(body, auth))


@app.get("/api/events/summary")
def events_summary(day: str | None = None, auth: str = Depends(require_household)):
    with db.get_conn() as conn:
        return observability.summary(conn, day=day)


def _base(request: Request) -> str:
    """优先用显式配置，否则跟随请求 Host（隧道/公网域名下自动正确）。

    显式配置了就照用，不因为本机探测不到就拒绝 —— 容器或云电脑里访问
    自己的公网域名失败是常态（DNS 回环、TLS 未就绪、反向代理还在起），
    但外部用户可能完全打得开。
    """
    if config.PUBLIC_BASE_URL:
        return config.PUBLIC_BASE_URL
    try:
        tunnel = config.BASE_URL_FILE.read_text().strip()
    except OSError:
        tunnel = ""
    if tunnel.startswith("http"):
        if _tunnel_ready(tunnel.rstrip("/")):
            return tunnel.rstrip("/")
        # 隧道挂了不该连本地查询一起堵死：降级用请求 Host。
        # 此时生成的采集链接只在本机有效，手机打不开，属可接受降级。
        logger.warning("隧道 %s 不可达，本次降级为请求 Host", tunnel)
    host = request.headers.get("host") or request.url.netloc
    scheme = request.headers.get("x-forwarded-proto") or request.headers.get("cf-visitor", "")
    if scheme.startswith("{"):
        scheme = "https" if '"https"' in scheme else "http"
    if not scheme:
        name = host.split(":")[0]
        local = (name in {"127.0.0.1", "localhost", "::1"}
                 or name.startswith("192.168.") or name.startswith("10.")
                 or (name.startswith("172.") and 16 <= int(name.split(".")[1] or 0) <= 31))
        scheme = "http" if local else "https"
    return f"{scheme}://{host}".rstrip("/")


@app.post("/api/scans")
def create_scan(body: dict = Body(...), request: Request = None,
                auth: str = Depends(require_household)):
    if not body.get("container_name") and not body.get("container_id"):
        raise HTTPException(400, "需要给出格子名称或容器 id")
    with db.get_conn() as conn:
        existing = archive.get_container(conn, body["container_id"]) if body.get("container_id") else None
        if body.get("container_id") and not existing:
            raise HTTPException(404, "容器不存在")
        payload = scan_service.create_scan(
            conn, _hid(body, auth),
            room=body.get("room") or "储物间",
            container_name=body.get("container_name") or existing["name"],
            container_type=body.get("container_type") or (existing["type"] if existing else "柜"),
            hint=body.get("hint") or (existing["hint"] if existing else None),
            container_id=body.get("container_id"),
            base=_base(request),
        )
    return payload


@app.post("/api/collect-links")
def create_collect_link(body: dict = Body(default={}), request: Request = None,
                        auth: str = Depends(require_household)):
    with db.get_conn() as conn:
        return scan_service.create_collect_link(conn, _hid(body, auth), base=_base(request))


@app.get("/collect/{token}")
def collect_page(token: str, request: Request):
    with db.get_conn() as conn:
        try:
            scan_service.resolve_collect(conn, token)
        except Exception:
            raise HTTPException(404, "采集链接不存在或已过期")
        link = scan_service.get_collect_link(conn, token)
        if link:
            hid = link["household_id"]
        else:
            scan = scan_service.get_scan_by_token(conn, token)
            if not scan:
                raise HTTPException(404, "采集链接不存在或已过期")
            hid = scan["household_id"]
    resp = FileResponse(config.STATIC_DIR / "collect.html", headers={"Cache-Control": "no-cache"})
    api_auth.set_session_cookie(resp, request, hid)
    return resp


@app.get("/api/collect/{token}")
def collect_info(token: str):
    with db.get_conn() as conn:
        try:
            return scan_service.resolve_collect(conn, token)
        except KeyError:
            raise HTTPException(404, "采集链接不存在")
        except ValueError as exc:
            raise HTTPException(410, str(exc))


@app.post("/api/collect/{token}/claim")
def claim_collect(token: str, body: dict = Body(...)):
    try:
        with db.get_conn() as conn:
            return scan_service.claim_collect(
                conn, token,
                room=body.get("room") or "储物间",
                container_name=body.get("container_name") or body.get("name") or "未命名格",
                container_type=body.get("container_type") or body.get("type") or "柜",
                hint=body.get("hint"),
            )
    except KeyError:
        raise HTTPException(404, "采集链接不存在")
    except ValueError as exc:
        raise HTTPException(410, str(exc))


@app.post("/api/scans/{scan_id}/retry")
def retry_scan(scan_id: str, auth: str = Depends(require_household)):
    """用已上传的片段重跑识别，不要求用户重录。"""
    with db.get_conn() as conn:
        scan = _scan_auth(conn, scan_id, auth)
    scan_service.process_scan(scan_id)
    with db.get_conn() as conn:
        scan = scan_service.get_scan(conn, scan_id)
        container = archive.container_view(conn, scan["container_id"])
        return scan_service.scan_payload(scan, container)


@app.get("/api/scans/{scan_id}/frames")
def scan_frames(scan_id: str, auth: str = Depends(require_household)):
    """宿主视觉模式：拿到抽好的帧（Agent 可直接读绝对路径）。"""
    with db.get_conn() as conn:
        try:
            _scan_auth(conn, scan_id, auth)
            return scan_service.scan_frames(conn, scan_id)
        except KeyError:
            raise HTTPException(404, "采集会话不存在")


@app.post("/api/scans/{scan_id}/host-candidates")
def host_candidates(scan_id: str, body: dict = Body(...), auth: str = Depends(require_household)):
    """宿主模型看完帧后，把清单写回候选（不调方舟，不计费）。"""
    items = body.get("items") or []
    if not items:
        raise HTTPException(400, "items 不能为空")
    with db.get_conn() as conn:
        try:
            _scan_auth(conn, scan_id, auth)
            return scan_service.apply_host_candidates(conn, scan_id, items)
        except KeyError:
            raise HTTPException(404, "采集会话不存在")
        except ValueError as exc:
            raise HTTPException(400, str(exc))


@app.get("/api/scans/{scan_id}")
def scan_status(scan_id: str, auth: str = Depends(require_household)):
    with db.get_conn() as conn:
        scan = _scan_auth(conn, scan_id, auth)
        container = archive.container_view(conn, scan["container_id"])
    return scan_service.scan_payload(scan, container)


@app.get("/api/tokens/{token}/scan")
def scan_by_token(token: str):
    with db.get_conn() as conn:
        scan = scan_service.get_scan_by_token(conn, token)
        if not scan:
            raise HTTPException(404, "采集链接不存在或已过期")
        container = archive.container_view(conn, scan["container_id"])
        payload = scan_service.scan_payload(scan, container)
        payload["chunks"] = len(scan_service.chunk_list(conn, scan["id"]))
    return payload


@app.post("/api/scans/{scan_id}/heartbeat")
def scan_heartbeat(scan_id: str, body: dict = Body(default={}), auth: str = Depends(require_household)):
    """R1：每 5 秒上报录制秒数与已传分片；只存元数据。"""
    try:
        with db.get_conn() as conn:
            _scan_auth(conn, scan_id, auth)
            state = scan_service.heartbeat(
                conn, scan_id, seconds=body.get("seconds"), parts=body.get("parts"),
                state=body.get("state"),
            )
            return {"status": "ok", "capture_state": state}
    except KeyError:
        raise HTTPException(404, "采集会话不存在")


@app.post("/api/scans/{scan_id}/retake")
def retake_scan(scan_id: str, auth: str = Depends(require_household)):
    """R2：重拍这一格。丢弃本次结果，旧档案不动。"""
    try:
        with db.get_conn() as conn:
            _scan_auth(conn, scan_id, auth)
            return scan_service.retake_scan(conn, scan_id)
    except KeyError:
        raise HTTPException(404, "采集会话不存在")


@app.post("/api/scans/{scan_id}/chunks")
def upload_chunk(scan_id: str, part: int = Form(...), file: UploadFile = File(...),
                 auth: str = Depends(require_household)):
    if shutil.disk_usage(config.DATA_DIR).free < 50 * 1024 * 1024:
        raise HTTPException(507, "存储空间不够了：先导出并清理旧视频，或改用手动记五件。")
    suffix = Path(file.filename or "chunk.webm").suffix or ".webm"
    tmp = Path(tempfile.mkstemp(suffix=suffix)[1])
    with open(tmp, "wb") as fh:
        shutil.copyfileobj(file.file, fh)
    size = tmp.stat().st_size
    if size == 0:
        tmp.unlink(missing_ok=True)
        raise HTTPException(400, "空片段")
    try:
        with db.get_conn() as conn:
            _scan_auth(conn, scan_id, auth)
            result = scan_service.add_chunk(conn, scan_id, part, tmp, size)
    except KeyError:
        tmp.unlink(missing_ok=True)
        raise HTTPException(404, "采集会话不存在")
    except ValueError as exc:
        tmp.unlink(missing_ok=True)
        raise HTTPException(410, str(exc))
    return result


@app.post("/api/scans/{scan_id}/finish")
def finish_scan(scan_id: str, auth: str = Depends(require_household)):
    try:
        with db.get_conn() as conn:
            _scan_auth(conn, scan_id, auth)
            payload = scan_service.finish_scan(conn, scan_id)
    except KeyError:
        raise HTTPException(404, "采集会话不存在")
    if payload["status"] == "processing":
        scan_service.run_processing(scan_id)
    with db.get_conn() as conn:
        scan = scan_service.get_scan(conn, scan_id)
        container = archive.container_view(conn, scan["container_id"])
        return scan_service.scan_payload(scan, container)


@app.post("/api/scans/{scan_id}/reset")
def reset_scan(scan_id: str, auth: str = Depends(require_household)):
    try:
        with db.get_conn() as conn:
            _scan_auth(conn, scan_id, auth)
            return scan_service.reset_scan(conn, scan_id)
    except KeyError:
        raise HTTPException(404, "采集会话不存在")


@app.post("/api/scans/{scan_id}/confirm")
def confirm_scan(scan_id: str, body: dict = Body(default={}), auth: str = Depends(require_household)):
    try:
        with db.get_conn() as conn:
            _scan_auth(conn, scan_id, auth)
            result = scan_service.confirm_scan(
                conn, scan_id, decisions=body.get("decisions") or [], all_ok=bool(body.get("all_ok"))
            )
            if result.get("status") in ("confirmed", "pending_change"):
                observability.record_events(conn, [{
                    "name": "confirm_finish", "household_id": _hid(body, auth), "scan_id": scan_id,
                    "payload": {"status": result.get("status"), "count": len(result.get("items") or [])},
                }], hid=_hid(body, auth))
            return result
    except KeyError:
        raise HTTPException(404, "采集会话不存在")


@app.post("/api/scans/{scan_id}/manual")
def manual_entry(scan_id: str, body: dict = Body(...), auth: str = Depends(require_household)):
    items = body.get("items") or []
    if not isinstance(items, list):
        raise HTTPException(400, "items 需要是数组")
    try:
        with db.get_conn() as conn:
            _scan_auth(conn, scan_id, auth)
            result = scan_service.manual_entry(conn, scan_id, items, note=body.get("note") or "手动记五件")
            if result.get("status") == "confirmed":
                observability.record_events(conn, [{
                    "name": "manual_add", "household_id": _hid(body, auth), "scan_id": scan_id,
                    "payload": {"count": len(result.get("items") or []), "source": "manual"},
                }], hid=_hid(body, auth))
            return result
    except KeyError:
        raise HTTPException(404, "采集会话不存在")
    except ValueError as exc:
        raise HTTPException(400, str(exc))


@app.post("/api/pending/{pending_id}/apply")
def apply_pending(pending_id: str, auth: str = Depends(require_household)):
    try:
        with db.get_conn() as conn:
            return scan_service.apply_pending(conn, pending_id)
    except KeyError:
        raise HTTPException(404, "待确认变更不存在")


@app.post("/api/query")
def query(body: dict = Body(...), auth: str = Depends(require_household)):
    text = (body.get("text") or "").strip()
    if not text:
        raise HTTPException(400, "说一句要找什么")
    hid = _hid(body, auth)
    started = time.time()
    with db.get_conn() as conn:
        result = retrieval.query(conn, hid, text)
        retrieval.log_metric(conn, "query", hid, {"status": result["status"],
                                                  "item_id": (result.get("card") or {}).get("item_id"),
                                                  "chars": len(text)})
        observability.record_events(conn, [{
            "name": "query_answer", "household_id": hid,
            "duration_ms": int((time.time() - started) * 1000),
            "payload": {"status": result["status"],
                        "item_id": (result.get("card") or {}).get("item_id")},
        }], hid=hid)
    return result


@app.post("/api/fill")
def fill(body: dict = Body(...), auth: str = Depends(require_household)):
    hid = _hid(body, auth)
    with db.get_conn() as conn:
        result = retrieval.fill(
            conn, hid,
            item_id=body.get("item_id"), text=body.get("text"),
            container_id=body.get("container_id"), layer=body.get("layer"),
            action=body.get("action") or "moved",
        )
        if result.get("status") == "ok":
            retrieval.log_metric(conn, "fill", hid, {"item_id": body.get("item_id"),
                                                     "action": result.get("action")})
            observability.record_events(conn, [{
                "name": "backfill_click", "household_id": hid,
                "payload": {"action": result.get("action"), "item_id": body.get("item_id")},
            }], hid=hid)
    return result


@app.post("/api/exports")
def create_export(body: dict = Body(default={}), request: Request = None,
                  auth: str = Depends(require_household)):
    hid = _hid(body, auth)
    with db.get_conn() as conn:
        return exporter.export_archive(conn, hid, base=_base(request))


@app.post("/api/exports/jobs")
def create_export_job(body: dict = Body(default={}), request: Request = None,
                      auth: str = Depends(require_household)):
    """R8：异步打包，前端轮询「正在打包 87/200」。"""
    hid = _hid(body, auth)
    with db.get_conn() as conn:
        job = exporter.create_job(conn, hid, base=_base(request))
    exporter.start_job(job["job_id"], hid, base=_base(request))
    return job


@app.get("/api/exports/jobs/{job_id}")
def export_job_status(job_id: str, auth: str = Depends(require_household)):
    with db.get_conn() as conn:
        job = exporter.get_job(conn, job_id)
    if not job:
        raise HTTPException(404, "导出任务不存在")
    if job.get("household_id") != auth:
        raise HTTPException(403, "无权访问其他家庭的导出任务")
    return job


@app.get("/d/{export_id}")
def download_export(export_id: str, auth: str = Depends(require_household)):
    with db.get_conn() as conn:
        row = exporter.get_export(conn, export_id)
    if not row:
        raise HTTPException(404, "导出包不存在或已过期")
    if row.get("household_id") != auth:
        raise HTTPException(403, "无权下载其他家庭的导出包")
    if row["expires_at"] < now().isoformat():
        raise HTTPException(410, "下载链接已过期，重新导出一次即可")
    path = Path(row["path"])
    if not path.exists():
        raise HTTPException(410, "导出包已清理")
    return FileResponse(path, filename="nana-archive.zip", media_type="application/zip")


@app.delete("/api/households/{household_id}/archive")
def delete_archive(household_id: str, confirm: bool = False,
                   auth: str = Depends(require_household)):
    if not confirm:
        raise HTTPException(400, "删除云端档案需要 confirm=true")
    if household_id != auth:
        raise HTTPException(403, "无权删除其他家庭的档案")
    with db.get_conn() as conn:
        return exporter.delete_archive(conn, household_id)


@app.get("/api/metrics/summary")
def metrics_summary(household_id: str | None = None, auth: str = Depends(require_household)):
    hid = api_auth.assert_household(auth, household_id)
    with db.get_conn() as conn:
        data = metrics.summary(conn, hid)
        data["events_today"] = observability.summary(conn)
    return data


@app.get("/api/storage")
def storage_status():
    free = shutil.disk_usage(config.DATA_DIR).free
    return {
        "free_bytes": free,
        "free_text": f"{free / 1024 / 1024:.0f} MB" if free < 1024 ** 3 else f"{free / 1024 ** 3:.1f} GB",
        "enough": free > 50 * 1024 * 1024,
        "message": "存储空间不够了：先导出并清理旧视频，或手动记五件。" if free <= 50 * 1024 * 1024 else "",
    }


@app.get("/media/{path:path}")
def media(path: str, auth: str = Depends(require_household)):
    target = (config.MEDIA_DIR / path).resolve()
    if not str(target).startswith(str(config.MEDIA_DIR.resolve())):
        raise HTTPException(403, "非法路径")
    if not target.exists() or not target.is_file():
        raise HTTPException(404, "素材不存在")
    return FileResponse(target)


# ---------------- MCP Streamable HTTP（采集 / 查询 / 回填 / 导出） ----------------
def _mcp_raw_token(request: Request | None) -> str:
    if request is None:
        return ""
    return (request.headers.get("x-nana-token") or request.headers.get("authorization") or "")


@app.post("/mcp")
def mcp_stream(body: dict = Body(...), request: Request = None):
    method = body.get("method")
    mid = body.get("id")
    params = body.get("params") or {}
    if method == "initialize":
        result = mcp_server.initialize(params)
        resp = JSONResponse({"jsonrpc": "2.0", "id": mid, "result": result})
        resp.headers["Mcp-Session-Id"] = new_id("mcps")
        return resp
    if method == "notifications/initialized":
        return Response(status_code=202)
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": mid, "result": {"tools": mcp_server.TOOLS}}
    if method == "tools/call":
        with db.get_conn() as conn:
            token = mcp_auth.resolve_token(conn, _mcp_raw_token(request))
            if not token:
                return JSONResponse(
                    {"jsonrpc": "2.0", "id": mid,
                     "error": {"code": -32001, "message": "缺少有效的纳纳 MCP token"}},
                    status_code=401,
                )
            raw_token = _mcp_raw_token(request).strip()
            if raw_token.lower().startswith("bearer "):
                raw_token = raw_token[7:].strip()
            result = mcp_server.call_tool(
                conn, params.get("name") or "", params.get("arguments") or {},
                token["household_id"], _base(request), raw_token=raw_token,
            )
        return {"jsonrpc": "2.0", "id": mid, "result": result}
    if method == "ping":
        return {"jsonrpc": "2.0", "id": mid, "result": {}}
    if method == "resources/list":
        return {"jsonrpc": "2.0", "id": mid, "result": {"resources": []}}
    if method == "prompts/list":
        return {"jsonrpc": "2.0", "id": mid, "result": {"prompts": []}}
    return JSONResponse(
        {"jsonrpc": "2.0", "id": mid,
         "error": {"code": -32601, "message": f"unsupported method: {method}"}},
        status_code=200,
    )


@app.get("/mcp")
def mcp_stream_get():
    return Response(status_code=405, headers={"Allow": "POST"})


@app.delete("/mcp")
def mcp_stream_delete():
    return Response(status_code=204)


# ---------------- 只读 MCP（验证别的 Agent 能不能读档案） ----------------
MCP_TOOLS = [
    {
        "name": "nana_search_archive",
        "description": "在家庭物品档案中只读检索：按物品名、别名、品类查询最后已知位置。",
        "inputSchema": {
            "type": "object",
            "properties": {"query": {"type": "string", "description": "要找的物品或位置"}},
            "required": ["query"],
        },
    },
    {
        "name": "nana_archive_overview",
        "description": "只读列出房间、容器与物品统计，不返回原始视频。",
        "inputSchema": {"type": "object", "properties": {}},
    },
]


@app.post("/mcp/read")
def mcp_read(body: dict = Body(...), request: Request = None):
    method = body.get("method")
    mid = body.get("id")
    if method == "initialize":
        result = {"protocolVersion": "2024-11-05", "capabilities": {"tools": {}},
                  "serverInfo": {"name": "nana-readonly", "version": "0.1.0"}}
    elif method == "tools/list":
        result = {"tools": MCP_TOOLS}
    elif method == "tools/call":
        params = body.get("params") or {}
        name = params.get("name")
        args = params.get("arguments") or {}
        with db.get_conn() as conn:
            token = mcp_auth.resolve_token(conn, _mcp_raw_token(request))
            if not token:
                return JSONResponse(
                    {"jsonrpc": "2.0", "id": mid,
                     "error": {"code": -32001, "message": "缺少有效的纳纳 MCP token"}},
                    status_code=401,
                )
            if name == "nana_search_archive":
                data = retrieval.query(conn, token["household_id"], args.get("query") or "")
            elif name == "nana_archive_overview":
                data = archive_overview(token["household_id"])
            else:
                return JSONResponse({"jsonrpc": "2.0", "id": mid,
                                     "error": {"code": -32601, "message": f"unknown tool: {name}"}}, status_code=200)
        result = {"content": [{"type": "text", "text": json.dumps(data, ensure_ascii=False)}]}
    elif method in ("notifications/initialized", "ping"):
        result = {}
    else:
        return JSONResponse({"jsonrpc": "2.0", "id": mid,
                             "error": {"code": -32601, "message": f"unsupported method: {method}"}}, status_code=200)
    return {"jsonrpc": "2.0", "id": mid, "result": result}
