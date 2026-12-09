# Croli 免费模型 → OpenAI 兼容网关（桌面版）

把 Croli 的免费模型池接成标准 OpenAI 接口，供 New API / SillyTavern / 任何 OpenAI 客户端使用。

**单进程，约 40 MB 内存。** 不需要 croli-server，不需要 ACP，不需要 196 MB 的 Claude SDK。

---

## 为什么现在能这么简单

早期版本要拉一整套官方客户端运行时：

```
旧架构（345 MB）
  bridge(21) + croli-server(51) + claude-agent-acp(98) + claude SDK(196)
```

后来 `ds.croli.net` 加了客户端版本校验，用 `csk_` 直连会被拒。当时以为只能借道官方客户端，
所以有了那套重量级方案。

**实际上那个校验只检查两个请求头**：

```
x-app: cli
User-Agent: claude-cli/2.1.300 (external, sdk-ts, agent-sdk/0.3.300)
```

签名协议本身**完全没变**，还是 6 行串 + ECDSA-P256/SHA-256。加上这两个头就能直连。

于是整个架构塌缩成一个文件：

```
新架构（约 40 MB）
  croli_gateway.py  ——  签名 + 协议转换 + HTTP 服务
```

---

## 协议速查

**签名串**（`\n` 连接，末尾不加换行）：

```
<METHOD 大写>
<pathname，不含 query>
<timestamp，Unix 秒>
<nonce，16 字节 hex>
<sha256(body) hex>
<sha256(csk_) hex>
```

签名 = `base64url(DER(ECDSA-P256/SHA-256))`，四个头：

```
x-croli-device-id:   sha256(0x04 || X || Y) 的 hex
x-croli-timestamp:   Unix 秒
x-croli-nonce:       16 字节 hex
x-croli-signature:   base64url(DER(...))
```

**关键细节**：签名只覆盖 pathname，**不含 query string**。所以 `?beta=true` 这类参数
可以随便加，不影响验签。

**device_id 的坑**：用 `sha256(0x04||X||Y)`（65 字节），不是裸的 `X||Y`。

---

## 安装

### 依赖

```bash
# Debian / Ubuntu
sudo apt install python3 python3-cryptography libsecret-tools gnome-keyring

# macOS
brew install python3 cryptography

# Windows
# 装 Python 3.9+，然后 pip install cryptography
```

### 一键安装

```bash
tar xzf croli-desktop.tar.gz
cd croli-desktop
bash install.sh
```

脚本会：检查 Python → 装 `cryptography` → 自动提取凭据 → 写账号文件 → 自检。

---

## 前提：先登录一次官方客户端

设备私钥由官方客户端生成并注册到服务端，**这个没法跳过**。

```bash
# 下载：https://croli.net/download
# 支持：macOS (Apple silicon / Intel)、Windows 10+、Linux (Ubuntu 22.04+)
```

登录一次，客户端就可以关掉了。之后本工具从系统 keyring 读那把私钥。

> **注意**：Croli 没有 Android / iOS 客户端。想在手机上用得先有桌面端导出的凭据。

---

## 手动提取凭据

```bash
python3 extract.py            # 只打印，不落盘
python3 extract.py --write    # 写入 ~/.config/croli-gateway/accounts/
python3 extract.py --qr       # 生成二维码（pip install qrcode）
```

它会自动找：

| 平台 | 数据目录 | keyring |
|---|---|---|
| Linux | `~/.config/Croli`、`~/.local/share/croli` | `secret-tool`（Secret Service） |
| macOS | `~/Library/Application Support/Croli` | `security find-generic-password` |
| Windows | `%APPDATA%\Croli`、`%LOCALAPPDATA%\Croli` | 凭据管理器 |

提取失败时的排查：

- **Linux**：keyring 要解锁。容器/无桌面环境用 `gnome-keyring-daemon --unlock`
- **macOS**：第一次会弹窗要钥匙串权限，点「允许」
- **Windows**：可能需要在客户端里重新登录一次

---

## 启动

```bash
python3 croli_gateway.py                    # 127.0.0.1:18900
python3 croli_gateway.py --host 0.0.0.0     # 局域网可访问
python3 croli_gateway.py --port 8080        # 换端口
python3 croli_gateway.py --add              # 加账号
python3 croli_gateway.py --list             # 列出并测试
```

验证：

```bash
curl -s http://127.0.0.1:18900/v1/models

curl -s http://127.0.0.1:18900/v1/chat/completions \
  -H 'Content-Type: application/json' \
  -d '{"model":"gpt-5.6-luna","messages":[{"role":"user","content":"hi"}]}'
```

---

## 接 New API / SillyTavern

```
类型     : OpenAI
Base URL : http://<IP>:18900
API Key  : 任意非空字符串
模型     : claude-opus-5.5
           gpt-6.1-sol
           gpt-5.6-luna
           DeepSeek-V4.1-Flash
```

流式、system prompt、多轮对话、图片输入都支持。

---

## 多账号

账号文件放在 `~/.config/croli-gateway/accounts/*.json`：

```json
{
  "id": "arch",
  "label": "Arch 容器",
  "csk": "csk_...",
  "devkey": "<base64 DER 私钥>"
}
```

加账号：

```bash
python3 croli_gateway.py --add
# 或者直接放一个 json 进去
```

网关按**轮询**分配请求。失败的账号会进入冷却（普通错误 60 秒，401/403 冷却 300 秒），
冷却期内自动跳过。

看状态：

```bash
curl -s http://127.0.0.1:18900/__status | python3 -m json.tool
```

---

## 每日签到与任务

`croli_daily_desktop.py` 负责签到和日常任务，跟网关是**两套独立凭据**：

| 用途 | 凭据 | 接口 |
|---|---|---|
| 调模型 | `csk_` + 设备私钥 | `ds.croli.net/v1/messages` |
| 签到 / 积分 | `access_token`（Clerk OAuth） | `ds.croli.net/credits/v1/*` |

所以账号文件里除了 `csk` / `devkey`，还要有 `access_token` / `refresh_token` / `expires_at`。

### 命令

```bash
python3 croli_daily_desktop.py              # 常驻：08:00~20:00 随机分散执行
python3 croli_daily_desktop.py --now        # 立即跑全部
python3 croli_daily_desktop.py --once main  # 只跑一个账号
python3 croli_daily_desktop.py --show       # 只看今日计划
python3 croli_daily_desktop.py --balance    # 只看余额
python3 croli_daily_desktop.py --login main # 重新登录（token 失效时）
```

### 每天能拿多少

| 项目 | 积分 |
|---|---|
| 签到 `daily-checkin` | +100（连续签到有额外奖励） |
| 首聊 `daily-first-chat` | +200 |
| 合计 | **+300 / 天 / 账号** |

首聊要先真实发一条对话，再上报 `agent_turn_completed` 事件才会结算。

### 随机分散

把 08:00~20:00 切成 N 段（N = 账号数），每段内随机取点，然后打乱账号顺序。
避免多个账号同一秒打上游，这是风控敏感点。

### 自动运行

```bash
mkdir -p ~/.local/share/croli-desktop
cp croli_daily_desktop.py ~/.local/share/croli-desktop/
cp croli-daily.service croli-daily.timer ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now croli-daily.timer
```

`croli-daily.timer` 在 UTC 00:00（= 北京时间 08:00）唤醒一次，脚本自己等到各自时刻。

### token 失效怎么办

```bash
python3 croli_daily_desktop.py --login 账号名
```

会打印一个 Clerk OAuth 链接，浏览器登录后把回调地址粘回来即可。
PKCE 的 verifier 会落盘在 `accounts/.login-<账号>.json`，即使进程退出也能续：

```bash
python3 croli_daily_desktop.py --login-url 账号名        # 只生成链接
python3 croli_daily_desktop.py --callback 账号名 '<url>' # 用落盘的 verifier 完成
```

### 已知限制

- **csk 被封不影响签到**。模型调用和积分是两套权限，`User has been banned` 只影响前者。
- 首聊如果网关不通，会自动改用内置签名直连上游。
- `refresh_token` 一旦失效只能重新走 `--login`，Clerk 不会自己恢复。

---

## 开机自启

### Linux（systemd user）

```bash
mkdir -p ~/.local/share/croli-desktop ~/.config/systemd/user
cp *.py run.sh ~/.local/share/croli-desktop/
cp croli-gateway.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now croli-gateway
```

### macOS（launchd）

```bash
cat > ~/Library/LaunchAgents/com.croli.gateway.plist <<'PLIST'
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN"
  "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>com.croli.gateway</string>
  <key>ProgramArguments</key><array>
    <string>/usr/local/bin/python3</string>
    <string>/Users/YOU/.config/croli-gateway/croli_gateway.py</string>
  </array>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
</dict></plist>
PLIST
launchctl load ~/Library/LaunchAgents/com.croli.gateway.plist
```

### Windows

用「任务计划程序」新建任务，触发器选「登录时」，操作填：

```
pythonw.exe C:\Users\YOU\.config\croli-gateway\croli_gateway.py
```

---

## 接口

| 方法 | 路径 | 说明 |
|---|---|---|
| `GET` | `/v1/models` | 模型列表 |
| `POST` | `/v1/chat/completions` | OpenAI 协议，支持 `stream` |
| `GET` | `/__status` | 账号池状态 |

---

## 踩过的坑

| 现象 | 原因 |
|---|---|
| `403 请将 Croli 升级到最新版本` | 缺 `x-app: cli` 头或 `claude-cli` UA |
| `403 当前设备无法使用` | 设备私钥没注册，或 `device_id` 算错（要用 `0x04\|\|X\|\|Y`） |
| `invalid_signature` | 签名串格式不对，或签了 query string |
| 返回 HTML 而不是 JSON | 被 Cloudflare 拦，检查 UA |
| `claude-opus-5.5` 回「temporarily restricted」 | 上游风控临时限流，换模型或等一会 |

---

## 模型状态（2026-12 实测）

```
✅ claude-opus-5.5
✅ gpt-6.1-sol
✅ gpt-5.6-luna
✅ DeepSeek-V4.1-Flash
❌ claude-sonnet-5     503 model_not_found
```

---

## 和旧方案的区别

| | 旧（bridge + croli-server） | 新（本工具） |
|---|---|---|
| 内存 | 345 MB | ~40 MB |
| 进程数 | 4+ | 1 |
| 冷启动 | 30-40 秒 | 瞬时 |
| 流式 | ❌ | ✅ |
| 依赖 | croli-server + ACP + SDK | 只要 Python |
| 账号轮询 | ✅ | ✅ |

---

## 风险提示

`app_install_bonus` 每个账号 2500 分，是拉新预算。多账号同机使用属于利用规则漏洞，
有风控风险。**不建议公开分发本工具，也不建议在同一台机器上堆太多账号。**

本项目仅供学习和个人研究使用。请遵守 Croli 的服务条款。

## License

MIT
