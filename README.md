# Croli Bridge

把 Croli 官方客户端内部的 `/r/` 本地代理暴露成标准 **OpenAI 兼容接口**，
供 New API / SillyTavern 等下游使用。全程 headless，不用开 GUI 客户端。

> 本项目仅用于学习和个人研究。请遵守 Croli 的服务条款，不要用于商业分发或大规模账号滥用。

---

## 背景：为什么不能直接签名调上游

早期版本（见 git 历史）直接复刻了 Croli 的设备签名协议：

```
签名串 6 行（\n 连接，末尾不加换行）
  METHOD
  pathname
  timestamp
  nonce
   sha256(body)
   sha256(csk_)
签名 = base64url(DER(ECDSA-P256/SHA-256))
头：x-croli-device-id / x-croli-timestamp / x-croli-nonce / x-croli-signature
```

**2026-12 起这条路被服务端封了。** `ds.croli.net` 增加了客户端版本校验，
用 `csk_` + 设备签名直连一律返回：

```
403 请将 Croli 升级到最新版本（0.0.18 及以上）后使用免费模型
```

改 UA 版本号无效（0.0.19 ~ 1.0.0 全试过）。**必须借道官方客户端自己的进程。**

---

## 现在怎么工作

```
下游 (New API / ST)
   ↓  http://<host>:18900   OpenAI 协议
croli_bridge_v2.py
   ├─ 拉起 croli-server（官方二进制）     ← 设备签名由它做
   ├─ 建 ACP 会话 → 派生 claude-agent-acp
   └─ 从子进程环境变量读出 /r/ 路由和 token
        ↓  http://127.0.0.1:<随机端口>/r/<固定16位hex>   Anthropic 协议
     ds.croli.net
```

### 关键发现：`CROLI_PORT=0`

**只有随机端口（`CROLI_PORT=0`）才会生成 `/r/<token>` 本地代理路由。**
固定端口（3089 / 3099 都试过）不生成，agent 会直接拿 `csk_` 打上游然后 403。

这一条是整件事的开关，找它花的时间比写其他所有代码加起来都多。

### 路由怎么拿

```bash
# 1. 启动 server（必须随机端口）
CROLI_TOKEN=xxx CROLI_PORT=0 croli-server --data-dir ~/.config/Croli

# 2. 建连接触发子进程
POST /api/acp_connect  {"agentType":"claude_code"}                      → connectionId
POST /api/acp_prompt   {"connectionId":..,"folderId":..,"blocks":[{"type":"text","text":"hi"}]}

# 3. 从 claude-agent-acp 子进程的 /proc/<pid>/environ 读
ANTHROPIC_BASE_URL   = http://127.0.0.1:<随机>/r/32e4034a3074324d   ← 这 16 位固定
ANTHROPIC_AUTH_TOKEN = <64 位 hex，每次启动都变>

# 4. 之后就是标准 Anthropic 协议
GET  <route>/v1/models
POST <route>/v1/messages
```

---

## 环境要求

| 项 | 说明 |
|---|---|
| Croli 客户端 | 解包后的官方 AppImage（提供 `resources/bin/<arch>/croli-server`） |
| 已登录账号 | 设备私钥必须已注册进 keyring（官方客户端登录过一次即可） |
| Python | 3.8+（只用标准库） |
| Node / npm | 供 `claude-agent-acp` 子进程使用 |
| gnome-keyring | 容器/无桌面环境需要，用来放设备私钥 |

支持的架构：`arm64` / `x64`（取决于你下的 AppImage）。

---

## 安装

### 1. 部署官方客户端

```bash
# AppImage 解包（不需要 FUSE）
7z x Croli-*.AppImage -o$HOME/croli-app
chmod +x $HOME/croli-app/croli

# 确认 server 二进制存在
ls $HOME/croli-app/resources/bin/*/croli-server
```

### 2. 登录一次（有桌面环境）

直接跑 `$HOME/croli-app/croli --no-sandbox`，点登录完成 OAuth。

### 3. 登录一次（无桌面 / 容器）

```bash
sudo apt install -y xvfb gnome-keyring libsecret-tools dbus-x11 x11-apps xdotool socat p7zip-full

Xvfb :99 -screen 0 1600x1000x24 -nolisten tcp &
export DISPLAY=:99
export XDG_RUNTIME_DIR=/run/user/$(id -u)
export DBUS_SESSION_BUS_ADDRESS="unix:path=$XDG_RUNTIME_DIR/bus"
echo -n '你的keyring密码' | gnome-keyring-daemon --unlock --components=secrets

$HOME/croli-app/croli --no-sandbox
```

无头机器点「登录」会调 xdg-open，用伪造浏览器截获 OAuth 链接，
在手机/本机浏览器登录后把 `http://127.0.0.1:PORT/callback?code=...` 拿回来重放。

> Clerk **只认 `127.0.0.1` 回调**，改成别的 IP 会 `redirect_uri_mismatch`。

验证私钥在位：

```bash
secret-tool lookup service croli username secret:free-device-key
```

### 4. 装 bridge

```bash
mkdir -p ~/croli-bridge
cp croli_bridge_v2.py start.sh ~/croli-bridge/
chmod +x ~/croli-bridge/start.sh

# 用户级 systemd
mkdir -p ~/.config/systemd/user
cp systemd/croli-bridge.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now croli-bridge
```

无 systemd 的容器用 `nohup` + 守护循环也行，`croli_bridge_v2.py` 自带 supervisor。

### 5. 验证

```bash
curl -s http://127.0.0.1:18900/__status
# {"api_port":42323,"route":"http://127.0.0.1:34029/r/32e4034a3074324d","healthy":true,...}

curl -s http://127.0.0.1:18900/v1/models | python3 -m json.tool

curl -s http://127.0.0.1:18900/v1/chat/completions \
  -H 'Content-Type: application/json' \
  -d '{"model":"claude-opus-5.5","messages":[{"role":"user","content":"say OK"}]}'
```

---

## 配置

全部走环境变量：

| 变量 | 默认 | 说明 |
|---|---|---|
| `CROLIB_PORT` | `18900` | 对外监听端口 |
| `CROLIB_HOST` | `0.0.0.0` | 对外监听地址 |
| `CROLI_HOME` | `~/.config/Croli` | 数据目录（含 `croli.db`） |
| `CROLI_BIN` | `~/croli-app/resources/bin/arm64/croli-server` | server 二进制路径 |

`start.sh` 里还可以设 `CROLI_KEYRING_PASS`（keyring 解锁密码），**不要把它写进仓库**。

---

## 接口

| 方法 | 路径 | 说明 |
|---|---|---|
| `GET` | `/v1/models` | 透传上游模型列表 |
| `POST` | `/v1/chat/completions` | OpenAI → Anthropic，非流式 |
| `GET` | `/__status` | 内部状态：api_port / route / healthy / conn |

已知限制：

- **不支持流式**（`stream:true` 会被忽略，返回完整 JSON）
- 只转换 `text` 块，图片/工具调用未实现
- 单并发：`call_anthropic` 持锁，串行转发

---

## 守护逻辑

后台线程每 10 秒跑一轮：

1. `croli-server` 死了 → 清进程 + 重启 + 重建路由
2. 子进程的 `BASE_URL` / `TOKEN` 变了 → 更新（token 每次启动都会变）
3. `/v1/models` 探活失败 → 重建 connection，还不行就重启 server

冷启动到路由就绪约 **30-40 秒**，期间请求返回 503 `route not ready`。

---

## 踩过的坑

| 现象 | 原因 |
|---|---|
| 403 返回 HTML | `urllib` 默认 UA 被 Cloudflare 拦，**必须带浏览器 UA** |
| 日志里找不到端口 | `croli-server` 的 tracing 输出到 **stderr**，不是 stdout |
| 配置不生效 | 数据库有两份：`~/.config/Croli/croli.db`（GUI）vs `~/.local/share/croli/croli.db`（headless） |
| 切免费池失败 | `~/.claude/settings.json` 的 env 会覆盖数据库配置，要先清空 |
| 用着用着 403 | 启动前没 `pkill` 旧的 `claude-agent-acp`，读到残留子进程的旧 token |
| 路由突然失效 | 杀掉 ACP 后 `/r/` 立即失效，ACP 和 SDK 两个进程必须留着 |

内存实测约 **345 MB**（bridge 21 + server 51 + acp 98 + claude SDK 196）。
SDK 那 196 MB 是官方二进制，优化不掉；用 Rust 重写 bridge 只能省 10 MB 左右，不值得。

---

## 已知模型（2026-12）

可用：`claude-opus-5.5`、`gpt-6.1-sol`、`gpt-5.6-luna`、`DeepSeek-V4.1-Flash`

上游可能临时 503 的：`claude-sonnet-5`、`gpt-5.6-sol`、`gpt-6-luna`

---

## 接 New API

```
类型     : OpenAI
Base URL : http://<bridge-host>:18900
Key      : 任意非空字符串
模型     : claude-opus-5.5, gpt-6.1-sol, gpt-5.6-luna, DeepSeek-V4.1-Flash
```

---

## License

MIT
