# legacy/ —— 旧方案（已停用）

这里的代码是 2026-12 之前的实现：借道官方客户端 `croli-server` 的 `/r/` 本地代理。

**现已不需要。** 根目录的 `croli_gateway.py` 直接签名调上游，只要一个进程。

保留供参考，主要是里面的技术发现还有价值：

## 为什么当初要走 `/r/`

`ds.croli.net` 加了客户端版本校验后，拿 `csk_` 直连一律返回：

```
403 请将 Croli 升级到最新版本（0.0.18 及以上）后使用免费模型
```

当时试遍了 UA 版本号（0.0.19 ~ 1.0.0）都不行，于是以为必须借道客户端进程。

## 核心发现：`CROLI_PORT=0`

**只有随机端口（`CROLI_PORT=0`）才会生成 `/r/<token>` 本地代理路由。**
固定端口（3089 / 3099 都试过）不生成，agent 会直接拿 `csk_` 打上游然后 403。

## 完整链路

```bash
# 1. 启动 server（必须随机端口）
CROLI_TOKEN=xxx CROLI_PORT=0 croli-server --data-dir ~/.config/Croli

# 2. 建连接触发子进程
POST /api/acp_connect  {"agentType":"claude_code"}                      → connectionId
POST /api/acp_prompt   {"connectionId":..,"folderId":..,"blocks":[{"type":"text","text":"hi"}]}

# 3. 从 claude-agent-acp 子进程的 /proc/<pid>/environ 读
ANTHROPIC_BASE_URL   = http://127.0.0.1:<随机>/r/32e4034a3074324d   ← 这 16 位固定
ANTHROPIC_AUTH_TOKEN = <64 位 hex，每次启动都变>
```

## 为什么放弃

| | 旧（legacy） | 新（根目录） |
|---|---|---|
| 内存 | 345 MB | ~29 MB |
| 进程 | 4 个（bridge + server + acp + sdk） | 1 个 |
| 冷启动 | 30-40 秒 | 瞬时 |
| 流式 | ❌ | ✅ |

345 MB 里最贵的是 claude SDK 的 196 MB，官方二进制，优化不掉。

## 当时踩的坑（对新方案仍适用）

- `urllib` 默认 UA 被 Cloudflare 拦 → **必须带浏览器 UA**
- `croli-server` 的 tracing 输出到 **stderr**，不是 stdout
- 数据库有两份：`~/.config/Croli/croli.db`（GUI）vs `~/.local/share/croli/croli.db`（headless）
- `~/.claude/settings.json` 的 env 会覆盖数据库配置
- 启动前必须 `pkill` 旧的 `claude-agent-acp`，否则读到残留子进程的旧 token
- 杀 ACP 后 `/r/` 路由立即失效

## 文件

| 文件 | 说明 |
|---|---|
| `croli_bridge_v2.py` | OpenAI→Anthropic 转换 + croli-server 生命周期管理 |
| `start.sh` | 启动脚本（含 keyring 解锁） |
| `croli-bridge.service` | systemd 用户服务 |
