# opencode2api

纯协议的 **OpenAI 兼容 AI 网关**:直接复刻 OpenCode 官方客户端发往
`opencode.ai/inference` 的请求,把 OpenCode 的推理额度变成标准
`/v1/chat/completions` 接口。运行期不依赖 opencode 安装 — 唯一用途是从
opencode 本地数据库读取 OAuth 凭证(也可用环境变量直接给)。

协议细节、门禁条件、session ID 算法见 [docs/provider-protocol.md](docs/provider-protocol.md)。

## 运行

```bash
uv sync
uv run opencode2api --port 8310
```

## 配置

四层来源,优先级高→低:**命令行参数 > 进程环境变量 > `.env` 文件 > 默认值**。

`.env` 默认找启动目录下的 `./.env`,其次 `~/.config/opencode2api/.env`,
`--config` / `OPENCODE2API_CONFIG` 可指定路径。全部可配项(带中文注释)见
[.env.example](.env.example):

```bash
cp .env.example .env   # 按需取消注释
```

客户端:

```python
from openai import OpenAI
c = OpenAI(base_url="http://127.0.0.1:8310/v1", api_key="x")
r = c.chat.completions.create(
    model="deepseek-v4.1-flash-free",
    messages=[{"role": "user", "content": "hello"}],
)
```

## 参数

| 参数 | 环境变量 | 默认 | 说明 |
|---|---|---|---|
| `--host/--port` | `OPENCODE2API_HOST/PORT` | 127.0.0.1:8310 | 监听地址 |
| `--base-url` | `OPENCODE2API_BASE_URL` | `https://opencode.ai/inference/openai/v1` | 上游 |
| `--db` | `OPENCODE2API_DB` | `~/.local/share/opencode/opencode.db` | 凭证来源 |
| `--directory` | `OPENCODE2API_DIRECTORY` | cwd | 写入 `<env>` 的工作目录 |
| `--user-agent` | `OPENCODE2API_USER_AGENT` | `opencode/latest/2.7.0/cli` | 客户端 UA(门禁校验) |
| `--client-name` | `OPENCODE2API_CLIENT_NAME` | `cli` | `x-opencode-client` 头 |
| `--lite-tools` | `OPENCODE2API_LITE_TOOLS` | off | 只发门禁所需的最小 `read` 工具 |
| `--log-level` | `OPENCODE2API_LOG_LEVEL` | `info` | 日志级别 |
| `--config` | `OPENCODE2API_CONFIG` | `./.env` | 配置文件路径 |

凭证(四选一,优先级高→低):`OPENCODE2API_ACCESS_TOKEN` +
`OPENCODE2API_ORG_ID`(须成对,可选 `OPENCODE2API_PROJECT_ID`)→
`OPENCODE2API_ANONYMOUS=true` 强制匿名 → opencode.db 自动读取 →
匿名 public 模式回落(`ANONYMOUS=auto`)。

### 匿名模式(没登录账号)

官方客户端未登录时发 `Authorization: Bearer public`、不发 org-id 头
(抓包证实,协议细节见 provider-protocol.md §13)。免费模型走**按出口 IP**
计的匿名配额;耗尽时上游回 429 `FreeUsageLimitError` + `Retry-After`
(约 60–70 分钟),网关识别大 `Retry-After` 后不再空烧重试,原样上抛:
非流式带 `Retry-After` 响应头,流式 error 载荷带 `retry_after` 字段。

## 端点

- `GET /v1/models` — 上游模型列表(60+,含 free/paid)
- `POST /v1/chat/completions` — 流式 + 非流式;`reasoning_content` 透传;
  工具调用透传为 OpenAI `tool_calls`(网关不执行工具,由客户端决定)
- `GET /healthz`

模型名接受 `deepseek-v4.1-flash-free` 或 `opencode/deepseek-v4.1-flash-free`。

## 与官方的对齐(避免封控)

每个请求都按官方客户端的形状铸造:

- 全部官方头:`x-opencode-client/org-id/project/session*`、`traceparent`、`b3`、
  gzip body、`opencode/latest/<version>/cli` UA
- 官方 system prompt(抓包切片)+ 每请求重建的 `<env>` 块与日期
- 官方 11 工具定义(`--lite-tools` 可退化)
- **合法 session ID**:`ses_` + `(~(ms*0x1000+counter) mod 2^48)` 的 12 位 hex
  + 14 位 base62,按官方 `identifier.ts` 算法铸造,并按会话粘滞
- **凭证自动刷新**:过期或上游 401 时先重读 db(桌面端可能已刷新),否则按官方
  device flow 调 `POST {server}/auth/device/token` 刷新,并回写 db 行保持与
  桌面端一致(refresh 会轮换 rt,不回写会把桌面端刷挂)

门禁全条件二分记录在 provider-protocol.md §4。

## 测试

```bash
uv run pytest tests/ -q                     # 163 个属性测试(全离线,~2s)
uv run python scripts/stability.py 10 stream   # 多轮流式稳定性(活体)
uv run python scripts/stability.py 6           # 多轮非流式(活体)
```

属性测试冻结了每个修过的 bug,`tests/gate_rules.py` 把服务端门禁六条件本地
再编码;全部隐含规矩的裁定(proven/反例/assumption)见
[docs/implicit-rules.md](docs/implicit-rules.md)。

## 结构

```
src/opencode2api/
├── __init__.py        CLI 入口(解析 CLI → 交给 config 解析)
├── config.py          四层配置:CLI > env > .env 文件 > 默认值
├── credentials.py     opencode.db 凭证读取(拷贝避开写锁)+ env 覆盖 + OAuth 刷新回写
├── provider.py        官方协议客户端:头铸造、ses_ ID、gzip、SSE 解码
├── system_prompt.py   官方 system prompt 组装(骨架+skills+date+env)
├── assets.py          抓包切片:静态 prompt 骨架 + 11 官方工具
└── gateway.py         FastAPI OpenAI 兼容层

tests/                 属性测试(pytest + hypothesis,全离线 MockTransport)
docs/implicit-rules.md 隐含规矩清单(proven/反例/assumption 全裁定)
.env.example           全配置项目录(中文注释)
```