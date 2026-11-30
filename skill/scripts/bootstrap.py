#!/usr/bin/env python3
"""纳纳本地引擎的引导器（stdlib only）。

目标：让 Skill 自己负责把引擎拉起来，用户/宿主不需要手动执行 run.sh。

对外只有一个函数：
    ensure() -> (base_url, info)

行为：
  1. 先看 state.json 里记录的端口能不能连上，能就复用；
  2. 再试默认端口；
  3. 都不行就从 engine 根目录拉起 uvicorn（detach，不阻塞宿主）；
  4. 轮询 /health，最多等 20 秒。

环境变量：
  NANA_HOME       引擎根目录（含 app/api.py）
  NANA_PYTHON     指定解释器
  NANA_STATE      state 目录，默认 ~/.nana
  NANA_PORT       首选端口，默认 8787
"""
from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

SKILL_DIR = Path(__file__).resolve().parents[1]
STATE_DIR = Path(os.environ.get("NANA_STATE", Path.home() / ".nana"))
STATE_FILE = STATE_DIR / "state.json"
ENGINE_LOG = STATE_DIR / "engine.log"

CANDIDATE_PORTS = [8787, 8788, 8789, 8879]


# ---------- 引擎定位 ----------

def find_engine_root() -> Path | None:
    """找含 app/api.py 的目录。发行包里是 skill/engine，开发期是 skill 的上一级。"""
    env = os.environ.get("NANA_HOME")
    if env:
        p = Path(env).expanduser()
        if (p / "app" / "api.py").is_file():
            return p

    for candidate in (
        SKILL_DIR / "engine",      # 发行包结构
        SKILL_DIR.parent,          # 开发期：skill/ 在项目根下
        SKILL_DIR.parent.parent,
        SKILL_DIR.parent.parent.parent,
    ):
        if (candidate / "app" / "api.py").is_file():
            return candidate.resolve()
    return None


def find_python(engine_root: Path) -> str:
    """优先用装好依赖的解释器。"""
    env = os.environ.get("NANA_PYTHON")
    if env and Path(env).is_file():
        return env

    candidates = [
        engine_root / ".venv" / "bin" / "python",
        Path("/opt/homebrew/Caskroom/miniconda/base/envs/nana/bin/python"),
        Path.home() / "miniconda3/envs/nana/bin/python",
        Path.home() / "anaconda3/envs/nana/bin/python",
    ]
    for c in candidates:
        if c.is_file():
            return str(c)
    return sys.executable


# ---------- 端口 ----------

def probe(port: int, timeout: float = 1.5) -> dict | None:
    """是纳纳就返回 health 内容，否则 None。"""
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=timeout) as r:
            data = json.loads(r.read().decode("utf-8"))
            if data.get("app") == "nana":
                return data
    except Exception:
        pass
    return None


def port_free(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            s.bind(("127.0.0.1", port))
            return True
        except OSError:
            return False


def load_state() -> dict:
    try:
        return json.loads(STATE_FILE.read_text("utf-8"))
    except Exception:
        return {}


def save_state(data: dict) -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    STATE_FILE.write_text(json.dumps(data, ensure_ascii=False, indent=2), "utf-8")


# ---------- 拉起 ----------

def spawn(engine_root: Path, port: int) -> subprocess.Popen:
    py = find_python(engine_root)
    host = os.environ.get("NANA_HOST", "127.0.0.1")
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    log = open(ENGINE_LOG, "ab")
    env = dict(os.environ)
    env["PORT"] = str(port)
    env.setdefault("NANA_ENGINE_AUTOSTART", "1")

    # 引擎自己的 .env 优先于宿主的进程环境
    env_file = engine_root / ".env"
    if env_file.is_file():
        for raw in env_file.read_text("utf-8").splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            env.setdefault(k.strip(), v.strip())

    proc = subprocess.Popen(
        [py, "-m", "uvicorn", "app.api:app", "--host", host, "--port", str(port)],
        cwd=str(engine_root),
        stdout=log,
        stderr=subprocess.STDOUT,
        start_new_session=True,   # detach：不阻塞宿主
        env=env,
    )
    return proc


def wait_health(port: int, seconds: float = 20.0) -> dict | None:
    deadline = time.time() + seconds
    while time.time() < deadline:
        data = probe(port)
        if data:
            return data
        time.sleep(0.6)
    return None


def tail_log(lines: int = 20) -> str:
    try:
        return "\n".join(ENGINE_LOG.read_text("utf-8", "ignore").splitlines()[-lines:])
    except Exception:
        return ""


def read_token(engine_root: Path) -> str:
    """读本地令牌；没有就当场签一个（单机场景，令牌即本机身份）。"""
    token_file = engine_root / "data" / "mcp_token.txt"
    try:
        tok = token_file.read_text("utf-8").strip()
        if tok:
            return tok
    except FileNotFoundError:
        pass

    py = find_python(engine_root)
    script = engine_root / "scripts" / "mcp_token.py"
    if not script.is_file():
        return ""
    try:
        subprocess.run(
            [py, str(script), "issue", "--household", "hh_default",
             "--label", "local-skill", "--output", "data/mcp_token.txt"],
            cwd=str(engine_root), check=True, capture_output=True, timeout=30,
        )
        return token_file.read_text("utf-8").strip()
    except Exception:
        return ""


def ensure(verbose: bool = False) -> tuple[str, dict]:
    """保证引擎可用，返回 (base_url, info)。info 里带 token 与 engine 根目录。"""
    if os.environ.get("NANA_BASE_URL"):
        base = os.environ["NANA_BASE_URL"].rstrip("/")
        root = find_engine_root()
        return base, {"source": "env", "engine": str(root) if root else "", "token": os.environ.get("NANA_TOKEN", "")}

    # 1) 只信任 state 里记录、且确实属于本包的引擎（避免误连另一份安装）
    state = load_state()
    engine_root = find_engine_root()
    want_host = os.environ.get("NANA_HOST", "127.0.0.1")
    if state.get("port") and probe(int(state["port"])):
        recorded = state.get("engine")
        same_engine = (not recorded) or (engine_root and Path(recorded).resolve() == engine_root.resolve())
        same_host = state.get("host", "127.0.0.1") == want_host
        if same_engine and same_host:
            token = read_token(engine_root) if engine_root else ""
            return f"http://127.0.0.1:{state['port']}", {
                "source": "state", "reused": True, "token": token, "engine": str(engine_root or ""),
                "port": state["port"], "host": want_host,
            }

    # 2) 需要拉起（不再盲探其他端口：同机多份安装时必然串味）
    if not engine_root:
        raise RuntimeError(
            "没找到纳纳引擎（app/api.py）。发行包应包含 engine/ 目录；"
            "开发期请设置 NANA_HOME 指向项目根。"
        )

    preferred = int(os.environ.get("NANA_PORT", "8787"))
    host = os.environ.get("NANA_HOST", "127.0.0.1")
    ports = [preferred] + [p for p in CANDIDATE_PORTS if p != preferred]
    port = next((p for p in ports if port_free(p)), None)
    if port is None:
        raise RuntimeError("8787-8879 没有空闲端口，先把占用的进程停掉再试。")

    proc = spawn(engine_root, port)
    data = wait_health(port, 20)
    if not data:
        raise RuntimeError(
            f"引擎启动失败（端口 {port}，pid {proc.pid}）。日志：\n{tail_log()}"
        )

    token = read_token(engine_root)
    save_state({"port": port, "pid": proc.pid, "engine": str(engine_root), "host": host,
                "at": time.strftime("%Y-%m-%dT%H:%M:%S")})
    if verbose:
        print(f"纳纳引擎已启动：http://{host}:{port}（pid {proc.pid}）", file=sys.stderr)
    return f"http://127.0.0.1:{port}", {"source": "spawned", "port": port, "pid": proc.pid,
                                        "token": token, "engine": str(engine_root), "host": host}


if __name__ == "__main__":
    base, info = ensure(verbose=True)
    print(json.dumps({"base_url": base, **info}, ensure_ascii=False, indent=2))
