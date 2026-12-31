# OpenCode Inference Provider Protocol — 逆向报告

独立网关 `opencode2api` 直连 `https://opencode.ai/inference/openai/v1`,不经过
`opencode serve`。本文档记录官方请求的完整复刻与网关侧门禁的反向验证。

所有结论均基于:

- **活体抓包**:第二个 `opencode serve --port 49400` 实例经 `HTTPS_PROXY` 走
  mitmproxy,TLS 解密后拿到官方请求的完整头与 body(`opencode 2.7.0`,
  模型 `deepseek-v4.1-flash-free`)。
- **门禁二分实验**:约 40 次受控 curl 对照,逐项钉死每个校验条件。
- **官方源码**:`packages/schema/src/identifier.ts`(anomalyco/opencode dev 分支)。

## 1. 官方请求(抓包原件)

```
POST https://opencode.ai/inference/openai/v1/chat/completions
  Authorization: Bearer st_<access-token>
  Content-Type: application/json
  Content-Encoding: gzip
  User-Agent: opencode/latest/2.7.0/cli
  x-opencode-client: cli
  x-opencode-org-id: org_01M40KPFTR0AZM4Q1AY99XTHHM
  x-opencode-project: c4179f511f34e42e5cc9608acba3b3471b0567f5
  x-opencode-session: ses_<12hex><14base62>
  x-opencode-session-id: ses_...
  x-session-affinity: ses_...
  x-session-id: ses_...
  traceparent: 00-<32hex>-<16hex>-01
  b3: <32hex>-<16hex>-1-<16hex>
```

Body(OpenAI 协议,gzip 压缩):

```json
{
  "model": "deepseek-v4.1-flash-free",
  "messages": [
    {"role": "system", "content": "<官方 harness system prompt, ~19KB>"},
    {"role": "user", "content": "..."}
  ],
  "tools": [ "edit", "glob", "grep", "question", "read", "shell",
             "skill", "subagent", "websearch", "write", "execute" ],
  "stream": true,
  "stream_options": {"include_usage": true},
  "max_completion_tokens": 32000
}
```

响应是标准 OpenAI SSE(`text/event-stream`),delta 含 `content` 与
`reasoning_content`,尾部 chunk 带 `usage`(含 opencode 扩展字段
`usage.opencode.billing_source` 等)。

## 2. 凭证

存于 opencode 本地库 `~/.local/share/opencode/opencode.db` 表 `credential`:

```json
{"type":"oauth","methodID":"device",
 "refresh":"rt_...","access":"st_...",
 "expires":<unix-ms>,
 "metadata":{"server":"https://opencode.ai/console",
             "accountID":"user_...","email":"...","orgID":"org_...",...}}
```

- `access`(st_)即 Bearer token;`expires` 约 14 天。
- `x-opencode-org-id` 取自 `metadata.orgID`。
- `x-opencode-project` 取 `project` 表首行 id(门禁不校验,可省)。
- 网关默认从 db 读取(db+wal+shm 拷到临时目录再读,避开写锁),
  也可用 `OPENCODE2API_ACCESS_TOKEN` / `OPENCODE2API_ORG_ID` 覆盖。

## 3. Session ID 算法(门禁核心)

`packages/schema/src/identifier.ts`:

```ts
current = BigInt(ms) * 0x1000n + BigInt(counter)   // counter ∈ 1..0xfff,每 ms 复位
value   = descending ? ~current : current           // session 用 descending
id      = prefix + hex(value 低 48 位, 12 位) + 14 位随机 base62
// base62: "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"
```

48 位截断:`ms * 0x1000` 是 53 位,取低 48 位写入 12 个 hex 字符。
反解:`ms ≈ (~field mod 2^48) >> 12`(模 2^36 意义下)。

**门禁校验**:推理网关解码这 12 位 hex,反演出的时间戳必须落在合法窗口内。
随机/全 hex 但时间乱走的 ID 一律 429。实验证据:

| session id 变体 | 结果 |
|---|---|
| 真实 ID | 200 |
| 真实 ID 改最后 1 字符(随机段) | 200 |
| 改第 1 字符(d→A/M/z/5) | 429 |
| 改第 4 字符(c→i) | 429 |
| `ses_aaaa…` / `ses_zzz…`(非 hex) | 429 |

## 4. 免费模型门禁(FreeUsageLimitError)完整条件

直接 curl(仅 `Authorization` + `x-opencode-org-id`)必吃 429/RegionError。
逐项二分结论 — **以下全部满足才放行**:

1. `Authorization: Bearer st_...` + `x-opencode-org-id`(必需)
2. `User-Agent` 形如 `opencode/<channel>/<version>/<name>`(curl UA 429;
   `opencode/foo` 429;`opencode/latest/2.7.0/cli` 200)
3. session 头 `x-opencode-session` / `x-session-affinity` / `x-session-id`
   **至少一个**,且 ID 通过 §3 的时间戳校验
   (单发 `x-opencode-session-id` 反而不够,实测需上述三者之一)
4. body `stream: true`(非流式 429)
5. `tools` 数组含名为 `read` 的工具(**按名字查**,假 schema 也能过)
6. system message 含 `<env>` 块,至少一行 `Working directory: ...`
   (纯 `<env>` 块即可通过;日期行、skills 段、CLAUDE.md 段均可省)

可选项:`max_completion_tokens`、`stream_options`、`x-opencode-project`、
`x-opencode-client`、`traceparent`、`b3`、gzip 编码 — 全部实测可省。

网关为最大保真度默认全带(11 个官方工具、完整头、gzip),
`--lite-tools` 可退化为仅最小 `read` 工具。

## 5. 官方 system prompt 结构

```
<静态骨架 ~10.3KB:harness 规则 + Code Mode 文档,"# Your Model" 三行可模板化>
<available_skills>…</available_skills>        (本机 skills,可省)
\n\nInstructions from: <path>\n<内容>          (AGENTS.md/CLAUDE.md,可省)
\n\nToday's date: <Ddd Mmm DD YYYY>
\n\nHere is some useful information about the environment you are running in:
<env>
  Working directory: <dir>
  Workspace root folder: <dir>
  Is directory a git repo: <yes|no>
  Platform: <linux|darwin|windows>
</env>
<尾部: Prefer /tmp/opencode ...>
```

静态骨架 + 11 个工具定义原样存于 `src/opencode2api/assets.py`(抓包切片)。

## 6. 其他

- `/models` 列表端点只需 Bearer + org-id(无门禁),61 个模型。
- 免费模型池有偶发 `server_error: Model is unavailable` 与
  `RegionError: not available in your country`(个别免费模型如
  `jev-1.13-free` 直连 API 有区域限制,官方客户端经 serve 可绕过)。
- 上游错误为 OpenAI 信封:`{"error":{"type":"FreeUsageLimitError","message":...}}`
  或 `{"type":"error","error":{...}}`(网关两者都解析)。
- `usage.opencode` 扩展字段:`billing_source`、`list_cost`、
  `tokens.{input,output,reasoning,cache_read,cache_write_5m,cache_write_1h}`。

## 7. 抓包方法(复现用)

```bash
mitmdump --listen-port 8888 -w /tmp/cap.flow --set ssl_insecure
HTTPS_PROXY=http://127.0.0.1:8888 \
NODE_EXTRA_CA_CERTS=~/.mitmproxy/mitmproxy-ca-cert.pem \
SSL_CERT_FILE=~/.mitmproxy/mitmproxy-ca-cert.pem \
  opencode serve --port 49400
# 建 session → POST /api/session/{id}/model → POST /api/session/{id}/prompt
```

注意:serve 启动后模型目录需要几秒加载,过早 prompt 会
`ModelUnavailableError`;新实例的密码打印在启动日志,不必是 service.json 的。