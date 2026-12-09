#!/usr/bin/env python3
"""Croli 每日任务：签到 + 首聊 + 领取。

积分接口走 /credits/v1/*，要 access_token（Clerk OAuth），跟网关的 csk_ 是两套凭据。

用法：
  python3 croli_daily.py                    # 常驻：08:00~20:00 随机分散执行
  python3 croli_daily.py --now              # 立即跑全部
  python3 croli_daily.py --once main        # 只跑一个
  python3 croli_daily.py --show             # 只看今日计划
  python3 croli_daily.py --balance          # 只看余额
  python3 croli_daily.py --login main       # 重新登录一个账号
"""
from __future__ import annotations

import argparse
import base64
import fcntl
import glob
import hashlib
import json
import os
import random
import secrets
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

ACC_DIR = os.environ.get(
    "CROLI_ACC_DIR", os.path.expanduser("~/.config/croli-gateway/accounts"))
CREDITS = "https://ds.croli.net/credits"
TOKEN_URL = "https://clerk.croli.net/oauth/token"
CLERK_ISSUER = "https://clerk.croli.net"
CLIENT_ID = "znV4SkcUsY1AektQ"
GATEWAY = os.environ.get("CROLIGW_URL", "http://127.0.0.1:18900")

TZ = timezone(timedelta(hours=8))
WINDOW_START = int(os.environ.get("CROLI_WIN_START", "8"))
WINDOW_END = int(os.environ.get("CROLI_WIN_END", "20"))
MIN_GAP = int(os.environ.get("CROLI_MIN_GAP", "600"))

UA = ("Mozilla/5.0 (Linux; Android 17; 25102RK69C) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/157.0.0.0 Mobile Safari/537.36")

CHAT_MODELS = ["gpt-6.1-sol", "gpt-5.6-luna", "DeepSeek-V4.1-Flash", "claude-opus-5.5"]

# 进程内锁
_locks: dict[str, threading.Lock] = {}
_locks_guard = threading.Lock()
_mem: dict[str, tuple[float, str]] = {}
MEM_TTL = 600
REFRESH_MIN_GAP = 300


def log(*a):
    print(*a, flush=True)


# ---------------------------------------------------------------- 网络

def http(method, url, token=None, body=None, form=None, timeout=40):
    data = None
    h = {"User-Agent": UA, "Accept": "application/json"}
    if form is not None:
        data = urllib.parse.urlencode(form).encode()
        h["Content-Type"] = "application/x-www-form-urlencoded"
    elif body is not None:
        data = json.dumps(body).encode()
        h["Content-Type"] = "application/json"
    if token:
        h["Authorization"] = "Bearer " + token
    r = urllib.request.Request(url, data=data, headers=h, method=method)
    try:
        with urllib.request.urlopen(r, timeout=timeout) as x:
            raw = x.read()
            try:
                return x.status, json.loads(raw)
            except Exception:
                return x.status, raw.decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read())
        except Exception:
            return e.code, {}
    except Exception as e:
        return 0, {"_error": str(e)}


# ---------------------------------------------------------------- 凭据

def acc_path(aid: str) -> str:
    return os.path.join(ACC_DIR, aid + ".json")


def load_acc(aid: str) -> dict:
    with open(acc_path(aid)) as f:
        d = json.load(f)
    d.setdefault("id", aid)
    return d


def save_acc(d: dict):
    p = acc_path(d["id"])
    tmp = p + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump({k: v for k, v in d.items() if not k.startswith("_")},
                  f, ensure_ascii=False, indent=1)
    os.replace(tmp, p)


def _tlock(aid: str) -> threading.Lock:
    with _locks_guard:
        if aid not in _locks:
            _locks[aid] = threading.Lock()
        return _locks[aid]


def refresh(aid: str, force: bool = False) -> tuple[bool, dict]:
    """带文件锁刷新 access_token，避免并发轮换把链断掉。"""
    lk = os.path.join(ACC_DIR, aid + ".lock")
    with _tlock(aid):
        fd = os.open(lk, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            deadline = time.time() + 30
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.time() > deadline:
                        return False, load_acc(aid)
                    time.sleep(0.5)

            acc = load_acc(aid)
            # 别人可能刚刷过
            if not force and acc.get("expires_at", 0) - 120 > time.time():
                return True, acc
            if time.time() - acc.get("refreshed_at", 0) < REFRESH_MIN_GAP and not force:
                if acc.get("expires_at", 0) > time.time():
                    return True, acc

            rt = acc.get("refresh_token")
            if not rt:
                return False, acc
            st, d = http("POST", TOKEN_URL, form={
                "grant_type": "refresh_token",
                "client_id": CLIENT_ID,
                "refresh_token": rt,
            })
            if st != 200 or not isinstance(d, dict) or "access_token" not in d:
                log("   token 刷新失败 %s: %s" % (st, str(d)[:160]))
                return False, acc
            acc["access_token"] = d["access_token"]
            if d.get("refresh_token"):
                acc["refresh_token"] = d["refresh_token"]
            acc["expires_at"] = int(time.time()) + int(d.get("expires_in") or 86400)
            acc["refreshed_at"] = int(time.time())
            save_acc(acc)
            _mem.pop(aid, None)
            return True, acc
        finally:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            finally:
                os.close(fd)


def token(aid: str) -> str | None:
    hit = _mem.get(aid)
    if hit and hit[0] > time.time():
        return hit[1]
    ok, acc = refresh(aid)
    if not ok:
        return None
    tok = acc.get("access_token")
    if tok:
        _mem[aid] = (time.time() + MEM_TTL, tok)
    return tok


def creds_get(aid: str, path: str, method="GET", body=None):
    tok = token(aid)
    if not tok:
        return 0, {"_error": "no token"}
    st, d = http(method, CREDITS + path, token=tok, body=body)
    if st == 401:
        # token 可能被服务端提前作废，强制刷一次再试
        _mem.pop(aid, None)
        ok, acc = refresh(aid, force=True)
        if ok and acc.get("access_token"):
            st, d = http(method, CREDITS + path, token=acc["access_token"], body=body)
    return st, d


# ---------------------------------------------------------------- 任务动作

def balance(aid: str):
    st, d = creds_get(aid, "/v1/account/balance")
    return d.get("balance") if st == 200 else None


def home(aid: str):
    st, d = creds_get(aid, "/v1/ops/home")
    return d if st == 200 else None


def checkin(aid: str):
    st, d = creds_get(aid, "/v1/ops/checkin", method="POST", body={})
    if st != 200:
        log("     签到 HTTP %s: %s" % (st, json.dumps(d, ensure_ascii=False)[:140]))
        return 0
    if d.get("alreadyCheckedIn"):
        log("     签到：今天已完成")
        return 0
    got = d.get("creditsAwarded") or 0
    streak = (d.get("streak") or {}).get("current")
    log("     签到：+%s 分（连续 %s 天）" % (got, streak))
    return got


def first_chat(aid: str, acc: dict):
    """走本地网关发一条最小对话，然后上报 agent_turn_completed。"""
    csk = acc.get("csk")
    if not csk:
        log("     首聊：没有 csk，跳过")
        return 0

    ok = False
    for model in CHAT_MODELS:
        st, _ = http("POST", GATEWAY + "/v1/chat/completions", token=csk, body={
            "model": model,
            "messages": [{"role": "user", "content": "hi"}],
            "max_tokens": 24,
        }, timeout=180)
        if st == 200:
            log("     对话 %s OK" % model)
            ok = True
            break
        log("     对话 %s 失败（%s），换下一个" % (model, st))
    if not ok:
        log("     首聊：所有模型都不通")
        return 0

    h = home(aid)
    if not h:
        log("     首聊：读不到任务列表")
        return 0

    for p in h.get("programs") or []:
        if p.get("key") != "daily-first-chat":
            continue
        for t in p.get("tasks") or []:
            if t.get("status") == "claimed":
                log("     首聊：今天已完成")
                return 0
            ek, pk = t.get("eventKey"), t.get("periodKey")
            st, d = creds_get(aid, "/v1/ops/events", method="POST", body={
                "eventId": "%s-%s" % (ek, pk),
                "eventKey": ek, "periodKey": pk, "count": 1,
            })
            if st == 200:
                got = d.get("autoGrantedCredits") or 0
                log("     首聊：%s" % ("+%s 分" % got if got else "已记录"))
                return got
            log("     首聊上报 HTTP %s: %s" % (st, json.dumps(d, ensure_ascii=False)[:140]))
            return 0
    return 0


def claim_all(aid: str):
    h = home(aid)
    if not h:
        return 0
    total = 0
    for p in h.get("programs") or []:
        for t in p.get("tasks") or []:
            if t.get("status") not in ("completed", "claimable"):
                continue
            for path in ("/v1/ops/claim", "/v1/ops/programs/claim"):
                st, d = creds_get(aid, path, method="POST",
                                  body={"programKey": p.get("key")})
                if st == 200:
                    got = d.get("creditsAwarded") or d.get("credits") or 0
                    log("     领取 %s：%s" % (p.get("key"), ("+%s 分" % got) if got else "ok"))
                    total += got
                    break
                if st == 404:
                    continue
                break
    return total


# ---------------------------------------------------------------- 登录

def login(aid: str):
    """重新登录：生成 Clerk OAuth 链接，用户浏览器登录后把回调贴回来。"""
    verifier = base64.urlsafe_b64encode(secrets.token_bytes(48)).rstrip(b"=").decode()
    challenge = base64.urlsafe_b64encode(
        hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    state = secrets.token_urlsafe(16)
    redirect = "http://127.0.0.1:53535/callback"

    q = urllib.parse.urlencode({
        "response_type": "code",
        "client_id": CLIENT_ID,
        "redirect_uri": redirect,
        "scope": "profile email offline_access",
        "code_challenge": challenge,
        "code_challenge_method": "S256",
        "state": state,
    })
    url = CLERK_ISSUER + "/oauth/authorize?" + q

    print("\n=== 重新登录 %s ===" % aid)
    print("\n1. 在浏览器打开这个链接并登录：\n")
    print(url)
    print("\n2. 登录后浏览器会跳到 http://127.0.0.1:53535/callback?code=...（打不开是正常的）")
    print("   把整个地址复制下来粘到这里。\n")
    raw = input("回调地址: ").strip()
    if not raw:
        print("已取消")
        return False

    parsed = urllib.parse.urlparse(raw)
    qs = urllib.parse.parse_qs(parsed.query)
    code = (qs.get("code") or [None])[0]
    if not code:
        print("❌ 地址里没有 code 参数")
        return False

    st, d = http("POST", TOKEN_URL, form={
        "grant_type": "authorization_code",
        "client_id": CLIENT_ID,
        "redirect_uri": redirect,
        "code": code,
        "code_verifier": verifier,
    })
    if st != 200 or not isinstance(d, dict) or "access_token" not in d:
        print("❌ 换取 token 失败 %s: %s" % (st, str(d)[:200]))
        return False

    try:
        acc = load_acc(aid)
    except FileNotFoundError:
        acc = {"id": aid, "label": aid, "csk": "", "devkey": ""}

    acc["access_token"] = d["access_token"]
    if d.get("refresh_token"):
        acc["refresh_token"] = d["refresh_token"]
    acc["expires_at"] = int(time.time()) + int(d.get("expires_in") or 86400)
    acc["refreshed_at"] = int(time.time())
    save_acc(acc)
    _mem.pop(aid, None)
    print("\n✅ 登录成功，token 已保存")
    print("   余额：%s" % balance(aid))
    return True


# ---------------------------------------------------------------- 调度

def load_all() -> list[dict]:
    out = []
    for p in sorted(glob.glob(os.path.join(ACC_DIR, "*.json"))):
        try:
            d = json.load(open(p))
            d.setdefault("id", os.path.splitext(os.path.basename(p))[0])
            out.append(d)
        except Exception as e:
            log("  ! %s 加载失败: %s" % (p, e))
    return out


def run_one(acc: dict):
    aid = acc["id"]
    log("\n【%s】%s  %s" % (aid, acc.get("email") or "-",
                           datetime.now(TZ).strftime("%H:%M:%S")))
    if not token(aid):
        log("   凭据不可用（refresh_token 失效），用 --login %s 重登" % aid)
        return None
    b0 = balance(aid)
    log("   余额：%s" % b0)
    got = checkin(aid)
    got += first_chat(aid, acc)
    got += claim_all(aid)
    b1 = balance(aid)
    d = (b1 or 0) - (b0 or 0)
    log("   结果：%s（%s%s，本日累计 +%s）" % (b1, "+" if d >= 0 else "", d, got))
    return d


def build_schedule(accs: list[dict], day: datetime):
    """窗口切成 n 段，每段随机取点，打乱账号顺序。"""
    start = day.replace(hour=WINDOW_START, minute=0, second=0, microsecond=0)
    end = day.replace(hour=WINDOW_END, minute=0, second=0, microsecond=0)
    span = int((end - start).total_seconds())
    n = len(accs)
    if n == 0:
        return []
    seg = span // n
    slots = []
    for i in range(n):
        lo, hi = i * seg, (i + 1) * seg
        slots.append(start + timedelta(seconds=random.randint(lo, max(lo, hi - 60))))
    order = list(range(n))
    random.shuffle(order)
    pairs = [(accs[order[i]], slots[i]) for i in range(n)]
    pairs.sort(key=lambda x: x[1])
    return pairs


def sleep_until(dt: datetime):
    while True:
        left = (dt - datetime.now(TZ)).total_seconds()
        if left <= 0:
            return
        time.sleep(min(left, 60))


def main():
    ap = argparse.ArgumentParser(description="Croli 每日任务")
    ap.add_argument("--now", action="store_true", help="立即跑全部")
    ap.add_argument("--at", help="指定时刻跑全部，如 09:30")
    ap.add_argument("--once", help="只跑一个账号")
    ap.add_argument("--show", action="store_true", help="只看今日计划")
    ap.add_argument("--balance", action="store_true", help="只看余额")
    ap.add_argument("--login", help="重新登录指定账号")
    args = ap.parse_args()

    if args.login:
        return 0 if login(args.login) else 1

    accs = load_all()
    if not accs:
        sys.exit("没有账号：%s" % ACC_DIR)

    log("=" * 62)
    log(datetime.now(TZ).strftime("%Y-%m-%d %H:%M:%S"), "Croli 每日任务")
    log("=" * 62)
    log("账号 %d 个，窗口 %02d:00~%02d:00" % (len(accs), WINDOW_START, WINDOW_END))

    if args.balance:
        for a in accs:
            log("  %-10s %-34s %s" % (a["id"], a.get("email") or "-", balance(a["id"])))
        return 0

    if args.once:
        tgt = [a for a in accs if a["id"] == args.once]
        if not tgt:
            sys.exit("没有账号 %s" % args.once)
        run_one(tgt[0])
        return 0

    if args.now or args.at:
        base = datetime.now(TZ)
        if args.at:
            hh, mm = args.at.split(":")
            base = base.replace(hour=int(hh), minute=int(mm), second=0, microsecond=0)
        for a in accs:
            sleep_until(base)
            run_one(a)
            time.sleep(random.randint(3, 12))
        return 0

    plan = build_schedule(accs, datetime.now(TZ))
    log("\n今日计划：")
    for a, t in plan:
        log("  %02d:%02d:%02d  %-8s %s" % (t.hour, t.minute, t.second,
                                           a["id"], a.get("email") or ""))
    log("")
    if args.show:
        return 0

    for a, t in plan:
        sleep_until(t)
        run_one(a)
    log("\n" + "=" * 62)
    log(datetime.now(TZ).strftime("%Y-%m-%d %H:%M:%S"), "全部完成")
    return 0


if __name__ == "__main__":
    sys.exit(main())
