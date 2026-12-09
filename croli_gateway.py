#!/usr/bin/env python3
"""Croli 桌面版网关 —— 直接签名调 ds.croli.net，不需要 croli-server。

架构对比：
    旧：bridge(21MB) + croli-server(51MB) + ACP(98MB) + SDK(196MB) = 345MB
    新：本文件一个进程                               = 约 40MB

原理：
    2026-12 起 ds.croli.net 加了客户端校验，但校验只看两个头：
        x-app: cli
        User-Agent: claude-cli/<版本> (external, sdk-ts, agent-sdk/<版本>)
    签名协议本身没变，仍是 6 行串 + ECDSA-P256/SHA-256。
    注意签名只覆盖 pathname，不含 query。

用法：
    python3 croli_gateway.py                    # 监听 127.0.0.1:18900
    python3 croli_gateway.py --host 0.0.0.0     # 对外
    python3 croli_gateway.py --add              # 交互式添加账号

环境变量：
    CROLIGW_PORT    监听端口（默认 18900）
    CROLIGW_HOST    监听地址（默认 127.0.0.1）
    CROLI_ACC_DIR   账号目录（默认 ~/.config/croli-gateway/accounts）
"""
from __future__ import annotations

import argparse
import base64
import getpass
import hashlib
import json
import os
import secrets
import sys
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

try:
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
except ImportError:
    sys.exit("需要 cryptography：pip install cryptography")

# ---------------------------------------------------------------- 常量

UPSTREAM = "https://ds.croli.net"
CLI_UA = "claude-cli/2.1.300 (external, sdk-ts, agent-sdk/0.3.300)"
ACC_DIR = os.environ.get(
    "CROLI_ACC_DIR", os.path.expanduser("~/.config/croli-gateway/accounts"))
LISTEN_PORT = int(os.environ.get("CROLIGW_PORT", "18900"))
LISTEN_HOST = os.environ.get("CROLIGW_HOST", "127.0.0.1")
TIMEOUT = int(os.environ.get("CROLIGW_TIMEOUT", "600"))

# 模型别名：对外名字 -> 上游真名
DEFAULT_MODELS = [
    "claude-opus-5.5",
    "gpt-6.1-sol",
    "gpt-5.6-luna",
    "DeepSeek-V4.1-Flash",
]


def log(*a):
    print("[gw]", *a, flush=True)


# ---------------------------------------------------------------- 凭据

class Account:
    """一个账号 = csk_ + 设备私钥。"""

    def __init__(self, data: dict):
        self.id = data["id"]
        self.csk = data["csk"]
        self.label = data.get("label") or self.id
        raw = data["devkey"]
        der = base64.b64decode(raw) if not raw.startswith("-----") else raw.encode()
        try:
            self.key = serialization.load_der_private_key(der, password=None)
        except Exception:
            self.key = serialization.load_pem_private_key(der, password=None)
        nums = self.key.public_key().public_numbers()
        point = b"\x04" + nums.x.to_bytes(32, "big") + nums.y.to_bytes(32, "big")
        self.device_id = hashlib.sha256(point).hexdigest()
        # 统计
        self.ok = 0
        self.fail = 0
        self.last_error = ""
        self.cooldown_until = 0.0
        self.inflight = 0

    def fail_once(self, msg: str, cooldown: float = 60):
        self.fail += 1
        self.last_error = msg[:160]
        self.cooldown_until = time.time() + cooldown

    def sign(self, method: str, path: str, body: bytes) -> dict:
        ts = str(int(time.time()))
        nonce = secrets.token_hex(16)
        msg = "\n".join([
            method.upper(),
            path,                                   # 只含 pathname，不含 query
            ts,
            nonce,
            hashlib.sha256(body).hexdigest(),
            hashlib.sha256(self.csk.encode()).hexdigest(),
        ]).encode()
        der = self.key.sign(msg, ec.ECDSA(hashes.SHA256()))
        return {
            "Authorization": "Bearer " + self.csk,
            "x-app": "cli",
            "User-Agent": CLI_UA,
            "anthropic-version": "2023-06-01",
            "x-croli-device-id": self.device_id,
            "x-croli-timestamp": ts,
            "x-croli-nonce": nonce,
            "x-croli-signature": base64.urlsafe_b64encode(der).rstrip(b"=").decode(),
        }


class Pool:
    """账号池：轮询 + 失败冷却 + 自动跳过。"""

    COOLDOWN = 60  # 失败后冷却秒数

    def __init__(self):
        self.accounts: list[Account] = []
        self.idx = 0
        self.lock = threading.Lock()

    def load(self, directory: str):
        os.makedirs(directory, exist_ok=True)
        accs = []
        for fn in sorted(os.listdir(directory)):
            if not fn.endswith(".json"):
                continue
            p = os.path.join(directory, fn)
            try:
                with open(p) as f:
                    accs.append(Account(json.load(f)))
            except Exception as e:
                log("跳过 %s: %s" % (fn, e))
        with self.lock:
            self.accounts = accs
        if accs:
            log("已加载 %d 个账号: %s" % (len(accs), ", ".join(a.label for a in accs)))
        else:
            log("⚠️  没有账号。运行 --add 添加。")

    def pick(self) -> Account | None:
        """轮询挑一个不在冷却期的账号。"""
        with self.lock:
            if not self.accounts:
                return None
            now = time.time()
            n = len(self.accounts)
            for i in range(n):
                a = self.accounts[(self.idx + i) % n]
                if a.cooldown_until <= now:
                    self.idx = (self.idx + i + 1) % n
                    return a
            # 全在冷却，挑最早恢复的
            a = min(self.accounts, key=lambda x: x.cooldown_until)
            self.idx = (self.accounts.index(a) + 1) % n
            return a

    def all(self) -> list[Account]:
        with self.lock:
            return list(self.accounts)


POOL = Pool()


# ---------------------------------------------------------------- 上游

def upstream(acc: Account, method: str, path: str, body: bytes | None,
             stream: bool = False):
    """返回 (status, headers, response_obj)。"""
    body = body or b""
    url = UPSTREAM + path
    h = acc.sign(method, path.split("?")[0], body)
    if body:
        h["Content-Type"] = "application/json"
    r = urllib.request.Request(url, data=body if body else None,
                               method=method, headers=h)
    try:
        resp = urllib.request.urlopen(r, timeout=TIMEOUT)
        return resp.status, resp.headers, resp
    except urllib.error.HTTPError as e:
        return e.code, e.headers, e
    except Exception as e:
        raise RuntimeError("上游连接失败: %s" % e)


# ---------------------------------------------------------------- 协议转换

def to_anthropic(body: dict) -> dict:
    """OpenAI chat.completions -> Anthropic messages。"""
    system, out = [], []
    for m in body.get("messages") or []:
        role = m.get("role")
        c = m.get("content")
        if role == "system":
            if isinstance(c, str):
                system.append(c)
            elif isinstance(c, list):
                system.extend(x.get("text", "") for x in c
                              if isinstance(x, dict) and x.get("type") == "text")
            continue
        if isinstance(c, list):
            blocks = []
            for x in c:
                if not isinstance(x, dict):
                    continue
                if x.get("type") == "text":
                    blocks.append({"type": "text", "text": x.get("text", "")})
                elif x.get("type") == "image_url":
                    # OpenAI image_url -> Anthropic image
                    u = (x.get("image_url") or {}).get("url", "")
                    if u.startswith("data:"):
                        head, b64 = u.split(",", 1)
                        mt = head.split(";")[0][5:] or "image/png"
                        blocks.append({"type": "image", "source": {
                            "type": "base64", "media_type": mt, "data": b64}})
            out.append({"role": "assistant" if role == "assistant" else "user",
                        "content": blocks or ""})
        else:
            out.append({"role": "assistant" if role == "assistant" else "user",
                        "content": c or ""})

    req = {
        "model": body.get("model") or "claude-opus-5.5",
        "max_tokens": body.get("max_tokens") or body.get("max_completion_tokens") or 4096,
        "messages": out,
    }
    if system:
        req["system"] = "\n".join(system)
    for k in ("temperature", "top_p"):
        if body.get(k) is not None:
            req[k] = body[k]
    if body.get("stop"):
        s = body["stop"]
        req["stop_sequences"] = [s] if isinstance(s, str) else s
    if body.get("stream"):
        req["stream"] = True
    return req


def to_openai(d: dict, model: str) -> dict:
    """Anthropic messages -> OpenAI chat.completion。"""
    text = "".join(p.get("text", "") for p in (d.get("content") or [])
                   if p.get("type") == "text")
    u = d.get("usage") or {}
    fin = d.get("stop_reason")
    return {
        "id": d.get("id", "chatcmpl-croli"),
        "object": "chat.completion",
        "created": int(time.time()),
        "model": model,
        "choices": [{
            "index": 0,
            "message": {"role": "assistant", "content": text},
            "finish_reason": {"end_turn": "stop", "max_tokens": "length",
                              "stop_sequence": "stop", "refusal": "content_filter"}.get(fin, "stop"),
        }],
        "usage": {
            "prompt_tokens": u.get("input_tokens", 0),
            "completion_tokens": u.get("output_tokens", 0),
            "total_tokens": u.get("input_tokens", 0) + u.get("output_tokens", 0),
        },
    }


def sse_chunk(model: str, delta: str, finish=None) -> bytes:
    obj = {
        "id": "chatcmpl-croli",
        "object": "chat.completion.chunk",
        "created": int(time.time()),
        "model": model,
        "choices": [{"index": 0, "delta": ({"content": delta} if delta else {}),
                     "finish_reason": finish}],
    }
    return ("data: " + json.dumps(obj, ensure_ascii=False) + "\n\n").encode()


# ---------------------------------------------------------------- HTTP

class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *a):
        sys.stderr.write("[req] " + (fmt % a) + "\n")

    # ---------- 工具 ----------
    def _json(self, code, obj):
        raw = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _err(self, code, msg, typ="invalid_request_error"):
        self._json(code, {"error": {"message": msg, "type": typ}})

    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(n) if n else b""
        return json.loads(raw) if raw else {}

    # ---------- GET ----------
    def do_GET(self):
        if self.path.startswith("/v1/models"):
            data = [{"id": m, "object": "model", "created": 0, "owned_by": "croli"}
                    for m in DEFAULT_MODELS]
            self._json(200, {"object": "list", "data": data})
            return
        if self.path.startswith("/__status"):
            accs = [{"id": a.id, "label": a.label, "device": a.device_id[:12],
                     "ok": a.ok, "fail": a.fail, "last_error": a.last_error,
                     "cooling": a.cooldown_until > time.time(),
                     "cool_left": max(0, int(a.cooldown_until - time.time()))}
                    for a in POOL.all()]
            self._json(200, {"accounts": accs, "port": LISTEN_PORT,
                             "upstream": UPSTREAM, "ua": CLI_UA})
            return
        self._err(404, "not found")

    # ---------- POST ----------
    def do_POST(self):
        if not self.path.startswith("/v1/chat/completions"):
            self._err(404, "not found")
            return
        try:
            body = self._body()
        except Exception as e:
            self._err(400, "bad json: %s" % e)
            return

        model = body.get("model") or "claude-opus-5.5"
        want_stream = bool(body.get("stream"))
        areq = to_anthropic(body)
        if want_stream:
            areq["stream"] = True
        payload = json.dumps(areq).encode()

        # 失败自动换账号重试（最多 3 个账号）
        st = hdrs = resp = None
        last_err = None
        for attempt in range(3):
            acc = POOL.pick()
            if not acc:
                self._err(503, "没有可用账号，请先 --add", "server_error")
                return
            try:
                st, hdrs, resp = upstream(acc, "POST", "/v1/messages", payload, want_stream)
            except Exception as e:
                last_err = str(e)
                acc.fail_once(last_err)
                continue
            if st == 200:
                acc.ok += 1
                break
            # 403/401 是设备或 key 的问题，冷却久一点
            last_err = "HTTP %d" % st
            acc.fail_once(last_err, 300 if st in (401, 403) else 60)
            if st in (401, 403):
                continue          # 换号试
            break                 # 4xx/5xx 直接返回，不浪费次数

        if st != 200:
            msg = resp.read().decode("utf-8", "replace")[:400] if resp else last_err
            code = st if st and st >= 400 else 502
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(msg.encode())))
            self.end_headers()
            self.wfile.write(msg.encode())
            return
        if not want_stream:
            try:
                data = json.loads(resp.read())
            except Exception as e:
                acc.fail_once("解析失败")
                self._err(502, "解析上游响应失败: %s" % e, "server_error")
                return
            self._json(200, to_openai(data, model))
            return

        # ---------- 流式：Anthropic SSE -> OpenAI SSE ----------
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "keep-alive")
        self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()

        def chunk(raw: bytes):
            self.wfile.write(b"%x\r\n" % len(raw) + raw + b"\r\n")
            self.wfile.flush()

        try:
            chunk(sse_chunk(model, "", None))
            for line in resp:
                line = line.strip()
                if not line.startswith(b"data:"):
                    continue
                payload = line[5:].strip()
                if payload == b"[DONE]":
                    break
                try:
                    ev = json.loads(payload)
                except Exception:
                    continue
                t = ev.get("type")
                if t == "content_block_delta":
                    d = ev.get("delta") or {}
                    if d.get("type") == "text_delta" and d.get("text"):
                        chunk(sse_chunk(model, d["text"]))
                elif t == "message_delta":
                    sr = (ev.get("delta") or {}).get("stop_reason")
                    fin = {"end_turn": "stop", "max_tokens": "length",
                           "refusal": "content_filter"}.get(sr, "stop")
                    chunk(sse_chunk(model, "", fin))
            chunk(b"data: [DONE]\n\n")
            chunk(b"")
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as e:
            log("流式中断:", e)


# ---------------------------------------------------------------- 账号管理

def add_account(directory: str):
    print("=== 添加 Croli 账号 ===\n")
    label = input("账号名（随便起，如 main）: ").strip() or "main"
    csk = input("csk_（从官方客户端或浏览器拿到）: ").strip()
    if not csk.startswith("csk_"):
        print("⚠️  csk_ 一般以 csk_ 开头，继续但请确认")
    print("\n设备私钥：支持三种输入")
    print("  1) 直接粘贴 base64/PEM")
    print("  2) 输入 @文件路径")
    print("  3) 输入 keyring，自动从系统 keyring 读")
    raw = input("私钥: ").strip()

    if raw == "keyring":
        import subprocess
        raw = subprocess.run(
            ["secret-tool", "lookup", "service", "croli", "username",
             "secret:free-device-key"],
            capture_output=True, text=True).stdout.strip()
        if not raw:
            print("❌ keyring 里没找到，先跑一次官方客户端登录")
            return
    elif raw.startswith("@"):
        with open(os.path.expanduser(raw[1:])) as f:
            raw = f.read().strip()

    data = {"id": label, "label": label, "csk": csk, "devkey": raw}
    try:
        acc = Account(data)
    except Exception as e:
        print("❌ 私钥解析失败: %s" % e)
        return

    os.makedirs(directory, exist_ok=True)
    path = os.path.join(directory, label + ".json")
    tmp = path + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)
    os.replace(tmp, path)

    print("\n✅ 已保存到 %s" % path)
    print("   device id: %s" % acc.device_id)
    print("\n测试连通性…")
    ok, msg = test_account(acc)
    print(("✅ " if ok else "❌ ") + msg)


def test_account(acc: Account):
    try:
        st, _, resp = upstream(acc, "GET", "/v1/models", None)
        if st == 200:
            data = json.loads(resp.read())
            n = len(data.get("data") or [])
            return True, "可用，%d 个模型" % n
        body = resp.read().decode("utf-8", "replace")[:200]
        return False, "HTTP %d: %s" % (st, body)
    except Exception as e:
        return False, str(e)


# ---------------------------------------------------------------- main

def main():
    ap = argparse.ArgumentParser(description="Croli 桌面网关")
    ap.add_argument("--host", default=LISTEN_HOST)
    ap.add_argument("--port", type=int, default=LISTEN_PORT)
    ap.add_argument("--acc-dir", default=ACC_DIR)
    ap.add_argument("--add", action="store_true", help="交互式添加账号")
    ap.add_argument("--list", action="store_true", help="列出账号并测试")
    args = ap.parse_args()

    if args.add:
        add_account(args.acc_dir)
        return

    POOL.load(args.acc_dir)

    if args.list:
        for a in POOL.all():
            ok, msg = test_account(a)
            print(("%-12s %-14s " % (a.label, a.device_id[:12])) +
                  ("✅ " if ok else "❌ ") + msg)
        return

    if not POOL.all():
        log("没有账号，先运行：python3 %s --add" % os.path.basename(__file__))
        return

    log("监听 %s:%d" % (args.host, args.port))
    log("上游 %s" % UPSTREAM)
    srv = ThreadingHTTPServer((args.host, args.port), Handler)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        log("退出")


if __name__ == "__main__":
    main()
