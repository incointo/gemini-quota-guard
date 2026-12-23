# Gemini Quota Guard

面向本地 OpenAI 兼容客户端（如 **Zotero PDF2zh + `pdf2zh_next`**）的轻量 **Gemini 赠金守卫代理**（纯 Python 标准库，零第三方依赖）。

复用 [`opencode-gemini-balance`](https://github.com/incointo/opencode-gemini-balance) 的 Edge 扩展写入的本地状态文件（`state.json`）与刷新指令文件（`request-<uuid>.json`），**无需修改 Edge 扩展或 OpenCode**，在每次请求发出前执行**赠金快照 + 本地实时 Token 估算**双保险熔断。

## 架构

```text
Zotero (zotero-pdf2zh / pdf2zh_next) 或其他 OpenAI 兼容客户端
   │  http://127.0.0.1:18890/v1 (使用本地占位 Key)
   ▼
Gemini Quota Guard (guard_proxy.py)
   ├── 读 %LOCALAPPDATA%\OpenCode\GeminiBalance\state.json
   ├── 写 request-<uuid>.json 触发 Edge 后台刷新账单
   ├── 实时累计响应 usage（含隐藏思考 Token）写入 ledger.json
   ├── 低于停止线 / Edge 离线 / 超过单日上限 → 立即返回 HTTP 402
   └── 放行后转发 → https://generativelanguage.googleapis.com/v1beta/openai
```

## 核心特性

- **请求级硬熔断（HTTP 402）**：超线直接拦截，不发往 Google，避免 OpenAI SDK 盲目重试。
- **双保险防账单延迟**：同时跟踪 Google Cloud Credits 账单快照与近 `billing_lag_window_sec`（默认 30 分钟）内本地未入账估算消费。
- **隐藏思考 Token 记账**：Gemini OpenAI 兼容接口可能把隐藏思考 Token 计入 `total_tokens` 而不计入 `completion_tokens`，代理按 `max(completion_tokens, reasoning_tokens, total_tokens - prompt_tokens)` 计费，防止漏算。
- **默认关闭翻译思考开销**：`override_reasoning_effort: "none"` 仅在客户端未显式传参时注入，降低全文翻译 Token 消耗并提升响应速度。
- **Edge 离线默认拦截（Fail-Closed）**：心跳超时（默认 90s）时拒绝转发，避免盲扣自费预付余额。
- **零密钥入客户端**：客户端只需填写本地占位令牌 `local-gemini-guard`；真实 Gemini API Key 在运行时从环境变量 `GEMINI_API_KEY` 或 `opencode.jsonc` 读取，且永不写入日志。
- **配置热加载**：修改 `config.json` 即时生效（如 `stop_threshold_jpy`、`daily_cap_jpy`）。

## 快速安装（Windows）

1. 先按 [`opencode-gemini-balance`](https://github.com/incointo/opencode-gemini-balance) 安装并启用 Edge 余额同步扩展。
2. 在本仓库目录运行：

   ```powershell
   .\install.ps1 -CreateShortcut
   ```

   脚本会将程序复制到 `%LOCALAPPDATA%\GeminiQuotaGuard`，首次安装自动生成 `config.json`（不覆盖已有配置），并可选在桌面创建「启动 Zotero 翻译服务.lnk」（默认通过 `wscript.exe` 调用 `Start-Zotero-Translate-Silent.vbs` 后台静默启动，无黑框、无任务栏图标）。
3. 若不使用 OpenCode 的 `opencode.jsonc`，请在运行前设置环境变量 `GEMINI_API_KEY`。

### 日常启停（后台静默模式）

- **静默启动**：双击桌面快捷方式「启动 Zotero 翻译服务」或 `%LOCALAPPDATA%\GeminiQuotaGuard\Start-Zotero-Translate-Silent.vbs`。
  - 自动在后台无窗口拉起 `guard_proxy.py`（`127.0.0.1:18890`）与 `zotero-pdf2zh` Server（`127.0.0.1:8890`，自动传递 `--update-mode=off` 跳过交互更新提示）。
  - 启动日志写入 `%LOCALAPPDATA%\GeminiQuotaGuard\launcher.log`，代理日志写入 `guard.log`，`pdf2zh` 服务端日志写入 `pdf2zh-server.log`。
- **停止服务**：在 PowerShell 运行：

  ```powershell
  powershell -NoProfile -ExecutionPolicy Bypass -File "$env:LOCALAPPDATA\GeminiQuotaGuard\Stop-Zotero-Translate.ps1"
  ```

- **前台调试**：如需查看实时输出窗口，可直接运行 `Start-Zotero-Translate.cmd` 或 `Start-Guard.cmd`。

## 接入 Zotero PDF2zh (`pdf2zh_next`)

打开 Zotero → **设置 → PDF2zh**：

| 设置项 | 推荐值 |
| --- | --- |
| Python 服务器 IP | `http://127.0.0.1:8890` |
| 翻译引擎 | `pdf2zh_next` |
| 最大 QPS / Pool Size | `1` / `0` |
| LLM API 配置管理 → 服务 | `OpenAI 兼容接口`（`openailiked`） |
| Base URL | `http://127.0.0.1:18890/v1` |
| API Key | `local-gemini-guard` |
| 模型名称 | `gemini-4-helium` |
| 顶部「翻译服务」 | `openailiked`（**务必同步切换**） |

> 默认 `Start-Zotero-Translate.cmd` 会从 `%USERPROFILE%\zotero-pdf2zh\server` 启动官方 `Start-Server-Windows.cmd`；如解压在其他目录，设置环境变量 `ZOTERO_PDF2ZH_SERVER_DIR` 即可。

## 本地接口

- `GET /health`：代理健康检查。
- `GET /balance`：返回实时放行状态、账单快照、未入账估算、有效赠金、停止线与当日统计。
- `POST /refresh`：强制原子写入 `request-<uuid>.json` 触发 Edge 立即刷新。
- `GET /v1/models`：返回模型列表（需 `Authorization: Bearer <local_api_key>`）。
- `POST /v1/chat/completions`：OpenAI 兼容转发端点（支持非流式与 SSE 流式 `usage` 采集）。

## 运行测试

```powershell
python -m unittest discover -s tests -v
```

## 安全与隐私说明

- 默认仅监听 `127.0.0.1`，**请勿改为 `0.0.0.0`**，避免向局域网暴露你的 Gemini API Key。
- `config.json`、`ledger.json`、`guard.log`、`state.json`、`request-*.json`、`.env` 均已在 `.gitignore` 中忽略，请勿提交到公开仓库。
- `config.example.json` 仅包含占位路径与默认单价（估算值仅供参考，实际费用以 Google Cloud 官方账单为准）。

## License

MIT
