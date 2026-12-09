#!/usr/bin/env python3
"""Croli 完整接入层：自动管理 croli-server、自动刷新 /r/ 路由与 token。

工作流程：
  后台线程每隔 N 秒检查一次：
    1. croli-server 活着吗？没活着就重启
    2. 子进程的 ANTHROPIC_BASE_URL / TOKEN 变了吗？变了就更新
    3. 定期用 /v1/models 探活，失败就重建 connection

对外提供 OpenAI 兼容接口。

环境变量：
  CROLI_HOME   数据目录（默认 ~/.config/Croli）
  CROLI_BIN    croli-server 路径
  CROLIB_PORT  监听端口（默认 18900）
"""
import json
import os
import re
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HOME = os.path.expanduser("~")
CROLI_HOME = os.environ.get("CROLI_HOME", os.path.join(HOME, ".config/Croli"))
CROLI_BIN = os.environ.get("CROLI_BIN",
                           os.path.join(HOME, "croli-app/resources/bin/arm64/croli-server"))
LISTEN_PORT = int(os.environ.get("CROLIB_PORT", "18900"))
LISTEN_HOST = os.environ.get("CROLIB_HOST", "0.0.0.0")

UA = ("Mozilla/5.0 (Linux; Android 17; 25102RK69C) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/157.0.0.0 Mobile Safari/537.36")

SRV_TOKEN = "crolib-" + os.urandom(10).hex()

S = {
    "proc": None,
    "api_port": None,
    "route": None,
    "token": None,
    "conn": None,
    "folder": None,
    "last_check": 0,
    "healthy": False,
}
LK = threading.Lock()


def log(*a):
    print("[crolib]", *a, flush=True)


# ---------------- croli-server 生命周期 ----------------
def srv_alive():
    p = S.get("proc")
    return p is not None and p.poll() is None


def start_server():
    env = dict(os.environ)
    env.update({
        "CROLI_TOKEN": SRV_TOKEN,
        "CROLI_PORT": "0",           # 关键：随机端口才启用 /r/
        "CROLI_DATA_DIR": CROLI_HOME,
        "PATH": os.path.join(HOME, ".npm-global/bin") + ":" + env.get("PATH", ""),
    })
    p = subprocess.Popen(
        [CROLI_BIN, "--data-dir", CROLI_HOME],
        env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        start_new_session=True)
    S["proc"] = p

    port, deadline = None, time.time() + 60
    while time.time() < deadline:
        line = p.stdout.readline()
        if not line:
            break
        m = re.search(r"http://127\.0\.0\.1:(\d+)", line.decode("utf-8", "replace"))
        if m:
            port = int(m.group(1))
            break
    if not port:
        raise RuntimeError("croli-server 启动失败")

    threading.Thread(target=_drain, args=(p,), daemon=True).start()
    S["api_port"] = port
    S["route"] = None
    S["token"] = None
    log("server 已启动，api_port =", port)
    time.sleep(2)
    return port


def _drain(p):
    try:
        for _ in p.stdout:
            pass
    except Exception:
        pass


def kill_all():
    """彻底清掉所有 croli 相关进程（除自己）。"""
    for pat in ("claude-agent-acp", "claude-agent-sdk", "croli-server"):
        try:
            subprocess.run(["pkill", "-9", "-f", pat],
                           timeout=10, stderr=subprocess.DEVNULL)
        except Exception:
            pass
    time.sleep(3)


# ---------------- 内部 API ----------------
def api(method, path, body=None, timeout=60):
    url = "http://127.0.0.1:%d%s" % (S["api_port"], path)
    data = json.dumps(body).encode() if body is not None else None
    r = urllib.request.Request(url, data=data, method=method, headers={
        "Authorization": "Bearer " + SRV_TOKEN,
        "Content-Type": "application/json",
        "User-Agent": UA,
    })
    with urllib.request.urlopen(r, timeout=timeout) as x:
        raw = x.read()
        return x.status, (json.loads(raw) if raw else None)


def pick_folder():
    import sqlite3
    db = os.path.join(CROLI_HOME, "croli.db")
    try:
        c = sqlite3.connect("file:" + db + "?mode=ro", uri=True)
        r = c.execute("select id from folder where deleted_at is null order by id limit 1").fetchone()
        c.close()
        if r:
            return r[0]
    except Exception:
        pass
    try:
        import datetime
        c = sqlite3.connect(db)
        now = datetime.datetime.now(datetime.timezone.utc).isoformat()
        ws = os.path.join(HOME, "croli-ws/chat")
        os.makedirs(ws, exist_ok=True)
        cur = c.execute(
            "insert into folder (name,path,last_opened_at,created_at,updated_at,is_open,sort_order,color,kind)"
            " values (?,?,?,?,?,?,?,?,?)",
            ("Chat", ws, now, now, now, 0, 0, "inherit", "regular"))
        c.commit()
        fid = cur.lastrowid
        c.close()
        return fid
    except Exception as e:
        log("建 folder 失败:", e)
        return None


# ---------------- 读子进程路由 ----------------
def child_route():
    """读当前 server 派生的 claude 子进程的 BASE_URL / TOKEN。"""
    try:
        out = subprocess.check_output(["ss", "-ltnp"], text=True, stderr=subprocess.DEVNULL)
    except Exception:
        out = ""
    try:
        pids = subprocess.check_output(["pgrep", "-f", "claude-agent-acp"], text=True).split()
    except Exception:
        return None

    for pid in pids:
        try:
            raw = open("/proc/%s/environ" % pid, "rb").read().decode("utf-8", "replace")
        except Exception:
            continue
        env = dict(kv.split("=", 1) for kv in raw.split("\0") if "=" in kv)
        base, tok = env.get("ANTHROPIC_BASE_URL", ""), env.get("ANTHROPIC_AUTH_TOKEN", "")
        if "/r/" not in base or not tok:
            continue
        m = re.search(r"127\.0\.0\.1:(\d+)/r/", base)
        if not m:
            continue
        port = int(m.group(1))
        # 该端口的监听者必须存在（简单校验）
        if (":%d " % port) not in out and (":%d\t" % port) not in out:
            continue
        return base.rstrip("/"), tok
    return None


def build_route():
    """建 connection + 发 prompt，触发子进程，然后读路由。"""
    fid = S.get("folder") or pick_folder()
    if not fid:
        return False
    S["folder"] = fid

    try:
        st, cid = api("POST", "/api/acp_connect", {"agentType": "claude_code"}, timeout=60)
        if st != 200:
            log("acp_connect 失败 status=", st)
            return False
        cid = cid if isinstance(cid, str) else str(cid).strip('"')
        S["conn"] = cid
    except Exception as e:
        log("acp_connect 异常:", e)
        return False

    try:
        api("POST", "/api/acp_prompt", {
            "connectionId": cid, "folderId": fid,
            "blocks": [{"type": "text", "text": "hi"}],
        }, timeout=90)
    except Exception as e:
        log("acp_prompt 异常:", e)

    for _ in range(30):
        time.sleep(1)
        r = child_route()
        if r:
            S["route"], S["token"] = r
            log("路由就绪:", r[0])
            return True
    log("等不到子进程路由")
    return False


def probe():
    """用 /v1/models 探活。"""
    if not S["route"] or not S["token"]:
        return False
    try:
        r = urllib.request.Request(S["route"] + "/v1/models", headers={
            "Authorization": "Bearer " + S["token"],
            "User-Agent": UA, "Accept": "application/json"})
        with urllib.request.urlopen(r, timeout=20) as x:
            return x.status == 200
    except Exception:
        return False


# ---------------- 守护线程 ----------------
def supervisor():
    while True:
        try:
            time.sleep(10)
            with LK:
                # 1. server 死了？重启
                if not srv_alive():
                    log("server 已退出，重启中…")
                    kill_all()
                    start_server()
                    build_route()
                    continue

                # 2. 路由/token 刷新
                r = child_route()
                if r:
                    if r != (S["route"], S["token"]):
                        log("路由更新 ->", r[0])
                        S["route"], S["token"] = r
                elif not S["route"]:
                    build_route()

                # 3. 探活失败 → 重建
                if S["route"] and not probe():
                    log("探活失败，重建连接…")
                    S["route"] = S["token"] = None
                    if not build_route():
                        log("重建失败，重启 server")
                        kill_all()
                        start_server()
                        build_route()
                S["healthy"] = bool(S["route"] and S["token"])
        except Exception as e:
            log("supervisor 异常:", e)


# ---------------- 协议转换 ----------------
def to_anthropic(b):
    msgs = b.get("messages") or []
    system, out = [], []
    for m in msgs:
        role, c = m.get("role"), m.get("content")
        if role == "system":
            if isinstance(c, str):
                system.append(c)
            elif isinstance(c, list):
                system.extend(x.get("text", "") for x in c if isinstance(x, dict))
            continue
        if isinstance(c, list):
            blocks = [{"type": "text", "text": x.get("text", "")}
                      for x in c if isinstance(x, dict) and x.get("type") == "text"]
            out.append({"role": role if role == "assistant" else "user", "content": blocks or ""})
        else:
            out.append({"role": role if role == "assistant" else "user", "content": c or ""})
    body = {"model": b.get("model") or "claude-opus-5.5",
            "max_tokens": b.get("max_tokens") or 4096, "messages": out}
    if system:
        body["system"] = "\n".join(system)
    if b.get("temperature") is not None:
        body["temperature"] = b["temperature"]
    if b.get("stop"):
        s = b["stop"]
        body["stop_sequences"] = [s] if isinstance(s, str) else s
    return body


def to_openai(d, model):
    text = "".join(p.get("text", "") for p in (d.get("content") or []) if p.get("type") == "text")
    u = d.get("usage") or {}
    return {
        "id": d.get("id", "chatcmpl-croli"), "object": "chat.completion",
        "created": int(time.time()), "model": model,
        "choices": [{"index": 0, "message": {"role": "assistant", "content": text},
                     "finish_reason": "stop" if d.get("stop_reason") == "end_turn" else "length"}],
        "usage": {"prompt_tokens": u.get("input_tokens", 0),
                  "completion_tokens": u.get("output_tokens", 0),
                  "total_tokens": u.get("input_tokens", 0) + u.get("output_tokens", 0)},
    }


def call_anthropic(path, body, timeout=300):
    with LK:
        route, token = S["route"], S["token"]
    if not route:
        raise RuntimeError("route not ready")
    data = json.dumps(body).encode() if body is not None else None
    r = urllib.request.Request(route + path, data=data,
                               method="POST" if data else "GET",
                               headers={"Authorization": "Bearer " + token,
                                        "Content-Type": "application/json",
                                        "anthropic-version": "2023-06-01",
                                        "User-Agent": UA, "Accept": "application/json"})
    with urllib.request.urlopen(r, timeout=timeout) as x:
        return x.status, json.loads(x.read())


# ---------------- HTTP ----------------
class H(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *a):
        sys.stdout.write("[req] " + (fmt % a) + "\n")
        sys.stdout.flush()

    def _send(self, code, obj):
        raw = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        if self.path.startswith("/v1/models"):
            try:
                st, d = call_anthropic("/v1/models", None)
                self._send(st, d)
            except urllib.error.HTTPError as e:
                self._send(e.code, {"error": {"message": e.read().decode()[:300]}})
            except Exception as e:
                self._send(503, {"error": {"message": str(e)}})
            return
        if self.path.startswith("/__status"):
            self._send(200, {"api_port": S["api_port"], "route": S["route"],
                             "healthy": S["healthy"], "conn": S["conn"]})
            return
        self._send(404, {"error": "not found"})

    def do_POST(self):
        if not self.path.startswith("/v1/chat/completions"):
            self._send(404, {"error": "not found"})
            return
        n = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(n) or b"{}")
        model = body.get("model", "claude-opus-5.5")
        try:
            st, d = call_anthropic("/v1/messages", to_anthropic(body))
            self._send(st, to_openai(d, model))
        except urllib.error.HTTPError as e:
            self._send(e.code, {"error": {"message": e.read().decode("utf-8", "replace")[:300]}})
        except Exception as e:
            self._send(503, {"error": {"message": str(e)}})


def main():
    log("清理旧进程…")
    kill_all()
    log("启动 croli-server…")
    start_server()
    log("建立路由…")
    build_route()

    threading.Thread(target=supervisor, daemon=True).start()

    log("监听 %s:%d" % (LISTEN_HOST, LISTEN_PORT))
    ThreadingHTTPServer((LISTEN_HOST, LISTEN_PORT), H).serve_forever()


if __name__ == "__main__":
    main()
