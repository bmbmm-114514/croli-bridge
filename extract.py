#!/usr/bin/env python3
"""从已登录的 Croli 官方客户端提取凭据，生成可导入的配置。

支持 Windows / macOS / Linux。原理：
    1. csk_     —— 从客户端数据库或直接调 /relay/api/deepseek/sk 领
    2. 设备私钥 —— 从系统 keyring 读（macOS Keychain / Windows 凭据管理器 / Linux Secret Service）

用法：
    python3 extract.py              # 自动检测，打印配置
    python3 extract.py --write      # 直接写入 croli_gateway 的账号目录
    python3 extract.py --qr         # 生成二维码（需要 qrcode 库）
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import platform
import shutil
import sqlite3
import subprocess
import sys

SERVICE = "croli"
USERNAME = "secret:free-device-key"


# ------------------------------------------------------------ 定位数据目录

def data_dirs() -> list[str]:
    """官方客户端可能的数据目录（按平台）。"""
    home = os.path.expanduser("~")
    sysname = platform.system()
    cands = []
    if sysname == "Darwin":
        cands += [
            os.path.join(home, "Library/Application Support/Croli"),
            os.path.join(home, "Library/Application Support/croli"),
            os.path.join(home, ".config/Croli"),
        ]
    elif sysname == "Windows":
        appdata = os.environ.get("APPDATA", "")
        local = os.environ.get("LOCALAPPDATA", "")
        cands += [
            os.path.join(appdata, "Croli"),
            os.path.join(appdata, "croli"),
            os.path.join(local, "Croli"),
            os.path.join(home, ".config/Croli"),
        ]
    else:
        cands += [
            os.path.join(home, ".config/Croli"),
            os.path.join(home, ".config/croli"),
            os.path.join(home, ".local/share/croli"),
        ]
    return [c for c in cands if os.path.isdir(c)]


def find_db() -> str | None:
    for d in data_dirs():
        p = os.path.join(d, "croli.db")
        if os.path.isfile(p):
            return p
    return None


def find_auth() -> dict | None:
    for d in data_dirs():
        p = os.path.join(d, "auth.json")
        if os.path.isfile(p):
            try:
                with open(p) as f:
                    return json.load(f)
            except Exception:
                pass
    return None


# ------------------------------------------------------------ 设备私钥

def devkey_keyring() -> str | None:
    """从系统 keyring 读设备私钥。"""
    sysname = platform.system()

    # Linux / BSD：secret-tool（Secret Service）
    if shutil.which("secret-tool"):
        for args in (
            ["secret-tool", "lookup", "service", SERVICE, "username", USERNAME],
            ["secret-tool", "lookup", "service", "croli", "username", "secret:free-device-key"],
            ["secret-tool", "lookup", "application", "croli", "key", "free-device-key"],
        ):
            try:
                out = subprocess.run(args, capture_output=True, text=True, timeout=10).stdout.strip()
                if out:
                    return out
            except Exception:
                pass
        # 枚举含 "croli" 的条目
        try:
            found = subprocess.run(
                ["secret-tool", "search", "--all", "--unlock", "service", "croli"],
                capture_output=True, text=True, timeout=10).stdout
            for line in found.splitlines():
                if line.startswith("secret") or "device" in line.lower():
                    pass
        except Exception:
            pass

    # macOS：security 命令
    if sysname == "Darwin":
        for svc in ("croli", "Croli", "croli.net"):
            for acct in (USERNAME, "free-device-key"):
                try:
                    out = subprocess.run(
                        ["security", "find-generic-password", "-s", svc, "-a", acct, "-w"],
                        capture_output=True, text=True, timeout=10).stdout.strip()
                    if out:
                        return out
                except Exception:
                    pass

    # Windows：凭据管理器（PowerShell）
    if sysname == "Windows":
        ps = (
            "$ErrorActionPreference='SilentlyContinue';"
            "foreach($t in 'croli','Croli'){"
            " $c=Get-StoredCredential -Target $t;"
            " if($c){ $c.GetNetworkCredential().Password } }"
        )
        try:
            out = subprocess.run(["powershell", "-NoProfile", "-Command", ps],
                                 capture_output=True, text=True, timeout=15).stdout.strip()
            if out:
                return out
        except Exception:
            pass
        # 回退：Windows Credential Manager 的 dir 输出
        try:
            out = subprocess.run(["cmdkey", "/list"], capture_output=True,
                                 text=True, timeout=10).stdout
            for line in out.splitlines():
                if "croli" in line.lower():
                    print("  提示：cmdkey 里有 Croli 条目，但无法直接读明文")
        except Exception:
            pass

    return None


def devkey_from_db(db: str) -> str | None:
    """有些版本把 key 存在 SQLite 里。"""
    try:
        c = sqlite3.connect("file:%s?mode=ro" % db, uri=True)
        tabs = [r[0] for r in c.execute(
            "select name from sqlite_master where type='table'")]
        for t in tabs:
            if "device" in t.lower() or "key" in t.lower() or "auth" in t.lower():
                cols = [r[1] for r in c.execute("pragma table_info(%s)" % t)]
                print("  候选表 %s: %s" % (t, cols))
        c.close()
    except Exception as e:
        print("  读库失败:", e)
    return None


# ------------------------------------------------------------ csk

def get_csk(auth: dict) -> str | None:
    """用 access_token 调 /relay/api/deepseek/sk 领 csk_（幂等）。"""
    at = auth.get("access_token")
    if not at:
        return None
    import urllib.request
    try:
        r = urllib.request.Request(
            "https://api.croli.net/relay/api/deepseek/sk", method="POST",
            data=b"{}",
            headers={"Authorization": "Bearer " + at,
                     "Content-Type": "application/json",
                     "Accept": "application/json",
                     "User-Agent": "claude-cli/2.1.300 (external, sdk-ts, agent-sdk/0.3.300)"})
        with urllib.request.urlopen(r, timeout=30) as x:
            d = json.loads(x.read())
        return d.get("sk") or d.get("csk") or d.get("data", {}).get("sk")
    except Exception as e:
        print("  领 csk 失败: %s" % e)
        return None


# ------------------------------------------------------------ main

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--write", action="store_true", help="写入账号目录")
    ap.add_argument("--name", default="default", help="账号名")
    ap.add_argument("--qr", action="store_true", help="输出二维码")
    args = ap.parse_args()

    print("=== Croli 凭据提取 ===\n")
    print("平台:", platform.system(), platform.machine())

    dirs = data_dirs()
    print("数据目录:", dirs or "未找到")
    db = find_db()
    print("数据库:", db or "未找到")

    auth = find_auth()
    print("auth.json:", "找到" if auth else "未找到")

    print("\n[1/2] 读设备私钥…")
    dk = devkey_keyring()
    if dk:
        print("  ✅ keyring 里读到了（%d 字符）" % len(dk))
    else:
        print("  ❌ keyring 里没有")
        if db:
            devkey_from_db(db)
        print("\n  可能原因：")
        print("   • 官方客户端还没登录过")
        print("   • Linux 需要 gnome-keyring / kwallet 且已解锁")
        print("   • 私钥不在 keyring，可尝试在客户端里重新登录一次")

    print("\n[2/2] 领 csk_…")
    csk = None
    if auth:
        csk = get_csk(auth)
        if csk:
            print("  ✅ %s…%s" % (csk[:12], csk[-6:]))
        else:
            print("  ❌ 领取失败（access_token 可能过期）")
    if not csk:
        csk = input("\n  手动粘贴 csk_（留空跳过）: ").strip() or None

    if not (dk and csk):
        print("\n❌ 凭据不全，无法生成配置")
        return 1

    cfg = {"id": args.name, "label": args.name, "csk": csk, "devkey": dk}

    print("\n=== 提取成功 ===")
    print(json.dumps({k: (v[:24] + "…" if k in ("csk", "devkey") else v)
                      for k, v in cfg.items()}, ensure_ascii=False, indent=2))

    if args.write:
        out_dir = os.path.expanduser("~/.config/croli-gateway/accounts")
        os.makedirs(out_dir, exist_ok=True)
        p = os.path.join(out_dir, args.name + ".json")
        tmp = p + ".tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump(cfg, f, ensure_ascii=False, indent=1)
        os.replace(tmp, p)
        print("\n✅ 已写入 %s" % p)
        print("   现在可以启动网关：python3 croli_gateway.py")

    if args.qr:
        try:
            import qrcode
            blob = base64.urlsafe_b64encode(
                json.dumps(cfg).encode()).decode()
            qr = qrcode.QRCode(border=1)
            qr.add_data("croli://" + blob)
            qr.make(fit=True)
            qr.print_ascii(invert=True)
            print("\n上面这串给手机 App 扫（或复制下面的文本）")
            print("croli://" + blob)
        except ImportError:
            print("\n未装 qrcode：pip install qrcode")

    return 0


if __name__ == "__main__":
    sys.exit(main())
