# OpenCode Inference Provider Protocol — 逆向报告

独立网关 `opencode2api` 直连 `https://opencode.ai/inference/openai/v1`,不经过
`opencode serve`。本文档记录官方请求的完整复刻与网关侧门禁的反向验证。

所有结论均基于:

- **活体抓包**:第二个 `opencode serve --port 49400` 实例经 `HTTPS_PROXY` 走
  mitmproxy,TLS 解密后拿到官方请求的完整头与 body(`opencode 2.7.0`,
  模型 `deepseek-v4.1-flash-free`)。
- **门禁二分实验**:约 40 次受控 curl 对照,逐项钉死每个校验条件。
- **官方源码**:`packages/schema/src/identifier.ts`(anomalyco/opencode dev 分支)。
- **二进制逆向**:`opencode.exe`(274MB,Bun 编译,内嵌 `/$bunfs/root/chunk-*.js` 模块)`dd` 抽取反混淆(§8–§12 与附录 A)。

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
---

# 二进制逆向部分(证据链)

以下内容来自 `opencode.exe` 的模块抽取与反混淆,与 §1–§7 的活体实验互为印证。

## 8. 请求组装管线

### 8.1 Session 亲和(`peH`,偏移 184640060)

```js
var peH=(H)=>H.parentID??H.fork?.sessionID??H.id;
```

不是哈希 — 亲和值就是 session 自身 id(或父 session id / fork 源 id),
即 §1 抓包里的 `ses_...` 全串。

### 8.2 SessionModelRequest(偏移 ~184671651)

模块 `@opencode/SessionModelRequest`:

```js
n$=peH(b),
M$=gu.request({model:W, http:{headers:{
  "x-opencode-session-id":b.id,
  ...b.parentID?{"x-opencode-parent-session-id":b.parentID}:{},
  "x-session-affinity":n$, "X-Session-Id":n$,
  ...b.parentID?{"x-parent-session-id":b.parentID}:{},
  "x-opencode-session":n$},
  fetch:iH.fetch},
  affinity:/^ses_[0-9a-f]{64}$/.test(n$)?n$.slice(4):n$,   // 去 ses_ 前缀
  cache:..., system:..., messages:..., tools:..., native:...})
```

- 头部三个亲和值 = 完整 `ses_` id(与抓包一致;二进制写 `X-Session-Id`,
  HTTP 头大小写不敏感,代理显示为小写)。
- `affinity:` 字段 = 去掉 `ses_` 前缀的 64-hex 部分,专供
  `prompt_cache_key` 使用(§11.2)。

`gu` = AI 门面(183080356):`{media,request:ci,generate:qn,text:Ga,stream:Za,
loop:ed,compact:sd,...}`;`ci` 归一化 spec `{model,system,messages,tools,
toolChoice,reasoning,native,http,apiKey,cache,affinity,includeRaw}`。

### 8.3 `model.request` 钩子(UA / project / client 注入)

同模块 provider 包装器:

```js
iH=yield*H.trigger("session","model.request",{...T, baseURL:b,
  headers:{...O.http?.headers,
    "User-Agent":Di(f),        // f = App 服务
    "x-opencode-project":v,    // v = 项目身份串
    "x-opencode-client":f.name}},...)
TH={...O, http:{...O.http,
  headers:Object.keys(iH.headers).length===0?void 0:iH.headers}}
```

插件/钩子链可再改这些头,结果整体替换 `http.headers`。

UA 构造(183250803,`@opencode/App`):

```js
function lxH(H={}){return{name:H.name??"opencode",version:H.version??"unknown",
  channel:H.channel??"unknown"}}
function Di(H){return`opencode/${H.channel}/${H.version}/${H.name}`}
```

Bun 启动参数(偏移 274672309):`--user-agent=opencode/latest/2.7.0/cli`
→ App = `{name:"cli",version:"2.7.0",channel:"latest"}`。
配置 schema 的 channel 合法值:`latest|stable|rc` — 与 §4 门禁实验一致,
网关按此格式校验 UA。

项目身份解析器(服务 `t8`,184647574):

```js
resolve:(XH,t$)=>n(t$)   // 有 VCS:直接透传 projectID
// 无 VCS:Ua.make(fs.fast("directory:"+canonical)) 快速哈希
```

`x-opencode-project` = `prj` 前缀 id(全局哨兵 `"global"`;workspace id
`wrk_`+base62,正则 `^wrk_[A-Za-z0-9_-]+$`;ID 生成 = 6 字节 hex + 随机
base62)或非 VCS 目录的 `fs.fast("directory:<dir>")` 哈希。抓包里那个
`c4179f51...`(60 hex)即目录哈希形态。

### 8.4 头合并与传输(182.81–182.97M)

顺序:api 级头 → model options 头 → request.http.headers(后者赢)。

- `fe`(182961513):`g=g1(f.model)?.headers?.({request:f});
  return {...f,http:{headers:{...g,...f.http?.headers}}}}` — api 级
  `x-session-affinity`/`x-grok-conv-id` 之类被请求侧覆盖。
- `Kt(e)` → `yy(...)`:model options http(settings 的 headers/body/query/
  timeout/encoding)与请求 http 逐 key 合并,`headers:Xt(...)` 同理。
- Auth(`s5`,182839199):`BPH(i,s)` → `{type:"api-key", env,
  header:s.header??"authorization", prefix:s.prefix??(header==="authorization"?"Bearer ":"")}`;
  `kK` → `{[i.header]:prefix+key}`;`xt` 应用 Bearer 头但**跳过**
  `request.http.headers` 里已存在的同名 key。
- 传输 `RPH`:URL = `ooH(endpoint,{request,body})` = baseURL+path(+query);
  body 覆盖层 `ba`(options.body JSON 覆盖协议 body);
  `OPH` → `Hj({url,body,headers,encoding})`。
- `bi`(fetch init):`content-type` 缺省 `application/json`;压缩时加
  `content-encoding: <encoding>`。`Hj`/`Oi`:node:zlib gzip(或 zstd),
  body > 2MiB(2097152)用 level 1。

### 8.5 gzip 选择(`np`,偏移 184437792+)

```js
ep=new Set([Kt.opencode,"opencode-go"]);
tp(url)= https && (host==="opencode.ai"||*.opencode.ai);
np=(i,s,d)=>{...OPENCODE_DISABLE_GZIP env 覆盖...;
  return ep.has(i.canonical??i.providerID)&&tp(d)?"gzip":void 0}
```

→ provider `opencode`/`opencode-go` 打到 opencode.ai 时请求体 gzip,
经 ModelResolver 写入 `options.http.encoding`。§4 实验证明 gzip 非门禁
必需,但它是官方指纹的一部分。

### 8.6 "opencode" provider 定义(190959889–190960900)

```js
SC=Z$({id:"opencode", name:"OpenCode",
  baseURL:"https://opencode.ai/inference/openai/v1",
  auth:oo("OPENCODE_API_KEY"),   // header authorization, prefix "Bearer "
  catalog:o,
  apis:{language:[
    Js.with({}),                                  // chat-completions
    $0.with({...s,metadataKey:"anthropic"}),      // .../inference/anthropic/v1, x-api-key
    z2.with({metadataKey:"openai",
      options:(t)=>HD(uA,{native:UC(t)})}),       // responses
    rK.with({...e,metadataKey:"google"}),         // .../inference/google/v1beta, x-goog-api-key
    $K.with({...e,...}), YV.with({metadataKey:"mistral"})],
    decision:[wa.with({baseURL:".../inference/systemone/v1",
      headers:{"TypeSafe-Danger-Zone-Images":"true"}}), kC.api], ...})
```

`Js=r$({name:"chat-completions",kind:"language",protocol:od,
path:"/chat/completions",transport:bo})`(190209897);`bo=Om.with().with({framing:yG})`
(SSE 解析在响应侧,推理请求**不带** `accept: text/event-stream`)。

generic openai-compatible:`dI`(190979402)`{id:"openai-compatible",
requireBaseURL:!0, auth:oo([]), apis:{language:[Js.with({}),Sm.with({options:uA})]}}`。

### 8.7 官方 chat 请求头全表(代码侧)

| 头 | 注入点 | 值 |
|---|---|---|
| `authorization` | auth `s5`/`xt` | `Bearer st_...`(OPENCODE_API_KEY env / settings.apiKey / oauth access) |
| `content-type` | `bi` | `application/json` |
| `content-encoding` | `np`+`bi` | `gzip`(仅 opencode.ai host,可 env 关) |
| `User-Agent` | `model.request` 钩子 | `opencode/latest/2.7.0/cli` |
| `x-opencode-client` | 同上 | `cli` |
| `x-opencode-project` | 同上 | `prj` id 或目录哈希 |
| `x-opencode-session-id` | SessionModelRequest | `ses_` 全 id |
| `x-opencode-parent-session-id` | 同上(有父时) | 父 session id |
| `x-session-affinity` / `X-Session-Id` / `x-opencode-session` | 同上 | `peH(session)` 全 id |
| `x-parent-session-id` | 同上(有父时) | 父 session id |
| `x-opencode-org-id` | provider `settings.headers`(本地配置/远程 config 文档) | `org_...` |
| `traceparent` / `b3` | 运行时遥测注入 | W3C trace |

## 9. Token 生命周期(设备 OAuth)

Console 插件(偏移 189.766M chunk + 186.1M regH)。
`TW="https://opencode.ai/console"`;`Gg(i)=metadata.server??TW`;
Console API 头 `sO(i)={authorization:"Bearer "+(oauth?access:key),
...orgID?{"x-org-id":orgID}:{}}`;OAuth client_id `$d="opencode-cli"`。

1. **授权**:`POST {server}/auth/device/code`,body
   `{client_id:"opencode-cli",supports_org_scope:true}` →
   `{device_code,user_code,verification_uri_complete,expires_in,interval}`。
2. **轮询**:`POST {server}/auth/device/token`,
   `{grant_type:"urn:ietf:params:oauth:grant-type:device_code",device_code,client_id}`
   → `{access_token,refresh_token,expires_in,org_id?}`;
   错误 `authorization_pending` / `slow_down`(+5s 再试)。
3. **补全**:`GET {server}/api/user` + `GET {server}/api/orgs`(Bearer)→
   credential `{type:"oauth",methodID:"device",access,refresh,
   expires:Date.now()+expires_in*1000,
   metadata:{server,accountID,email,orgID,orgName}}`(即 §2 db 里的行)。
4. **刷新**:`POST {Gg(server)}/auth/device/token`,
   `{grant_type:"refresh_token",refresh_token:s.refresh,client_id:"opencode-cli"}`
   → 新 access/refresh/expires_in/org_id;400+`invalid_grant` → 重新登录。
5. **撤销**:`POST {server}/auth/oauth/revoke`,form
   `{token,token_type_hint:"refresh_token",client_id}`。

**chat 侧怎么拿到 access**:全库 `type==="oauth"?...access:...key` 模式
只出现 4 处 — voice settings(186089358)、console API 头、usage 端点
(186104952)、websearch 工具(189771293,已核实)。chat 请求走通用桥:
`Integration.connection.resolve`(183283144)——

```js
if(refresh && expired) yield* H.refresh(...)   // 过期即刷新
```

apiKey 解析顺序:`OPENCODE_API_KEY` env → provider settings.apiKey →
integration connection credential 的 access token(过期自动刷新)。
`x-opencode-org-id` 由 provider `settings.headers` 携带(本地配置或远程
config 文档下发)。

**远程配置**:`GET {Gg}/api/v2/config`(sO 头)→ schema
`{providers,model,default_agent,compaction,tool_output,media,warming,agents,
mcp,policies,websearch}`,作为 `Config.IntegrationDocument` 应用。另有
`/api/v2/instructions`、`/api/v2/skills`、`/api/websearch`、
`/api/policies/current-budgets`、`/zen/go/v1/usage`(Bearer+`x-opencode-org-id`)。

**`ze` http.response 钩子**(providerID ∈ opencode 系):
429 + body 含 `FreeLimitGoActiveError` → 重拉 console config(30s 节流);
401/403 → 重解析 connection 并把响应改写为
`{error:{type:"authentication_error",message}}`。

## 10. 错误映射与重试

`jp(i)`(184452649),QuotaExceeded + 响应体分类:

| 上游 | 客户端标签 | 用户消息 |
|---|---|---|
| `FreeLimitGoActiveError` | `provider.go-active` | "Switch to an OpenCode Go model..." |
| `FreeUsageLimitError` | `provider.free-limit` | "Free usage limit reached. Connect a provider or subscribe to OpenCode Go to keep going, or switch models." |
| `BudgetLimitError` | | 预算消息 |
| `GoUsageLimitError` | | Go 用量消息 |
| 403 + `subscription_sharing` | chatgpt-limit 消息 | |

标签集:RateLimit / QuotaExceeded / ContextOverflow / PayloadTooLarge /
MediaLimit / InvalidReasoning / InvalidRequest / Authentication /
ContentFilter / Provider / InvalidOutput / Timeout。上下文溢出用正则表
`Pi`(182847787 附近,/prompt is too long/i 等)识别。

重试:钩子 `"session","retry"` 携带 `{retry,attempt,delay}`(插件可决策;
如 google 插件:503/504 → attempt≤3 重试,delay `2000*2^(attempt-2)`;
401 attempt 2 → 刷 oauth credential)。

`RegionError` 在二进制里**无客户端出现点** — 纯服务端错误类型(与 §6 观察
一致)。finish_reason 映射 `xo`:error/network_error/stop/length/
content_filter/tool_calls。

## 11. Body 构造细节

### 11.1 chat-completions(`OpenAIChat.fromRequest` = `bG`,190222087+)

```js
{model, messages, tools:mapped, tool_choice,
 stream:true,
 ...(capabilities?.streamUsage??true)?{stream_options:{include_usage:true}}:{},
 ...(zaiToolStream&&hasTools)?{tool_stream:true}:{},
 max_completion_tokens|max_tokens: s.maxTokens,
 temperature, top_p, frequency_penalty, presence_penalty, seed, stop,
 ...ho(s,store,hasTools)}
```

`mo()` 选 token 上限字段名:`max_tokens` 仅限 deepseek/moonshot/together/
zai|zhipu(+coding-plan)/nvidia/cerebras/chutes/cloudflare,其余
`max_completion_tokens`(抓包里 deepseek-v4.1-flash-free 实际带
`max_completion_tokens`,说明该表按 provider 而非模型前缀匹配)。

`ho` 附加:`store`(capabilities.store,`yo()` 仅 openai/azure host 为 true)、
`prompt_cache_key`(仅 `model.capabilities.cache.affinity` 为真)、缓存 TTL
`z9`(`"24h"`→`prompt_cache_retention`,否则 `prompt_cache_options:{ttl}`)、
`reasoning_effort`、`verbosity`、`service_tier`、`parallel_tool_calls`、
`metadata`、`safety_identifier`。

### 11.2 prompt_cache_key = 亲和串(182842870+)

```js
yPH=(i)=>{let s=i.capabilities?.cache; return s===!1?void 0:s?.affinity};
xPH=(i)=>{...s.length<=64?s.join(""):s.slice(0,64).join("")}
```

`cache.affinity` 来自 provider 兼容性开关 `supportsPromptCacheKey`
(`Yf`,184437792)。key 值即 §8.2 的 64-hex 亲和串。

### 11.3 responses API 变体(`p$H`)

`{stream:true, max_output_tokens, temperature, top_p, penalties, store,
metadata, safety_identifier, stream_options:{include_obfuscation},
prompt_cache_key, include, reasoning:{effort,summary}, text:{verbosity},
service_tier, max_tool_calls, parallel_tool_calls, truncation}`;
默认 native options `uA={native:{store:!1,
include:["reasoning.encrypted_content"]}}`(190273383)。

## 12. 网关身份材料排查(ticket / org-id / 免费判定)

- **`x-opencode-ticket`**:全二进制 15 处命中逐一核实,全部是本地
  `opencode serve` 的 PTY/WebSocket connect ticket 与 MCP client token
 (`/api/experimental/client-mcp/token`、`/api/experimental/persistent-pty/:id/connect`)。
  推理请求上**没有**任何签名 ticket。
- **`x-opencode-org-id`** 代码命中仅 3 处:voice(186089358)、console
  usage(186104952)、字符串池(122503640);chat 侧经 settings.headers。
- **免费模型判定** `$lH`(183335643 附近):

```js
(H)=>H.cost.length>0&&!H.cost.some((i)=>i.input>0)   // 全 0 价 = free
```

  无 connection/apiKey 时 provider 以 `apiKey:"public"` 激活、仅启用免费
  模型;env `OPENCODE_DISABLE_FREE_MODELS` 关掉;排序偏好
  `["big-pickle","deepseek-v4.1-flash-free","muse-spark-1.3-contributor-free"]`。
- **`.well-known`**:`{origin}/.well-known/opencode` →
  `{auth,config,remote_config:{url,headers}}`(`{env:VAR}` 替换,183.2M)。

**结论**:官方客户端在推理请求上携带的身份材料就是 §8.7 的头集 +
gzip body;网关侧的强校验(经 §3/§4 实验钉死)是 **UA 格式** +
**session 亲和头携带时间戳合法(§3 的 12-hex 反解窗口)**。ticket/签名
机制不存在于客户端。

## 附录 A:偏移索引

| 内容 | 偏移 |
|---|---|
| Bun 启动参数(UA) | 274672309 |
| 字符串池 `x-opencode-org-id` | 122503640 |
| App/UA `lxH`/`Di` | 183250803 |
| AI 门面 `gu` | 183080356 |
| 免费模型判定 `$lH` | ~183335643 |
| 头合并 `fe` | 182961513 |
| Auth `s5`/`BPH` | 182839199 |
| prompt_cache_key `xPH` | 182842870 |
| 溢出正则 `Pi` | ~182847787 |
| 传输 `RPH`/`bi`/`Hj` | ~182865881 |
| Integration.connection.resolve | 183283144 |
| Project.resolve | 183198578 |
| gzip 选择 `np`/compat `Yf` | 184437792 |
| provider 工厂 `Z$` | 184353516 |
| 亲和 `peH` | 184640060 |
| 项目解析器 `t8` | 184647574 |
| SessionModelRequest | ~184671651 |
| 错误映射 `jp` | 184452649 |
| Claude Agent 头 | 189625599 |
| "opencode" provider 定义 | 190959889–190960900 |
| openai-compatible `dI` | 190979402 |
| chat-completions `Js`/path | 190209897 |
| responses `uA` | 190273383 |
| `OpenAIChat.fromRequest` `bG` | 190222087 |
| console 插件 | 189.766M chunk / 186.1M |
| websearch oauth 桥 | 189771293 |
| voice org-id | 186089358 |
| console usage org-id | 186104952 |

---

## 13. 匿名模式(未登录账号)

活体证据:fresh data dir(`XDG_DATA_HOME=/tmp/oc-anon/data`)+ 无凭证的
`opencode serve` 挂 mitmproxy 抓包(`/tmp/anon_flows.txt`)。

### 13.1 客户端切换条件

无凭证(db 无 active credential)且 **`OPENCODE_DISABLE_FREE_MODELS` 未设置**
→ 客户端进入 public 模式(二进制模块区 `s` 标志,dd 抽取核实)。

### 13.2 请求形状

```
Authorization: Bearer public        ← 字面量,不是 st_ 令牌
x-opencode-org-id: (缺席)            ← 不是空串,整个头不发
x-opencode-project: <项目 hash>      ← 照发
其余同登录态:4 个 session 头、UA、gzip、traceparent、b3
```

- `GET /models`:只需 `Bearer public`,直接 200。
- `POST /chat/completions`:过 §4 六门禁即可(R1 的 org-id 由 public
  豁免 — 无 org 也到达配额检查)。

### 13.3 配额

匿名免费池**按出口 IP** 计。耗尽 → `429 FreeUsageLimitError` +
`Retry-After`(实测 3713–4331s,逐次变化,是配额退避不是固定窗口):

```json
{"type":"error","error":{"type":"FreeUsageLimitError","message":"Free usage limit reached. ..."}}
```

复验(2027-01-01 07:33 GMT,同 IP):public → 429(Retry-After 4184),
登录 st_ 对照 → 200 —— 机制成立,该 IP 匿名配额当时耗尽。

第三方印证:pi-free-provider 文档同样记载 `Bearer public` + 每 IP 匿名配额
+ Bun TLS 客户端形状门。

### 13.4 网关实现

- `OPENCODE2API_ANONYMOUS`:`auto`(默认,无凭证自动落 public)/
  `true`(强制)/ `false`(禁用回落)。
- `org_id` 为空 → 不发 `x-opencode-org-id` 头(chat 与 models 同)。
- `Retry-After > 30s` 的 429 短路:不再烧 3 次重试,原样上抛
  (非流式带 `Retry-After` 响应头;流式 error 载荷带 `retry_after`)。
