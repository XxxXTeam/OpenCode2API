# 隐含规矩清单(implicit rules)

开发期修过的每个 bug 都固化成了属性测试;代码里所有没写明的隐含规矩在这份
清单里逐条裁定:**proven**(有测试钉死)/ **counterexample**(找到反例)/
**assumption**(只能信,测不到)。

测试基建:

- `tests/gate_rules.py` — 服务端门禁规则的本地再编码(§3–§4 二分实验的可执行形式)
- `tests/conftest.py` — MockTransport / opencode.db schema fixture / SSE 构造器
- 运行:`uv run pytest tests/ -q`(163 个测试,~2s,全离线)

门禁谓词本身是对服务端 best reconstruction 的证明,不是对活体门禁的证明 —
活体证据在 [provider-protocol.md](provider-protocol.md) §3–§4。

## 1. Bug → 属性测试对照

| # | 修过的 bug | 钉死它的测试 |
|---|---|---|
| 1 | 随机 `ses_` ID 吃上游 429 | `test_session_id.py::test_minted_ids_match_ses_re` 等 8 个 |
| 2 | 只发 `x-opencode-session-id` 不够门禁 → 四头全带 | `test_session_id.py::test_all_four_session_headers_equal_minted_sid` |
| 3 | 401 重试空转 → db 重读 + oauth 刷新兜底 | `test_retry.py::test_401_*`(db 路径/oauth 路径各一) |
| 4 | 刷新轮换 rt 不回写刷挂桌面端 → `save()` 回写 | `test_credentials.py::test_*writeback*` |
| 5 | `{"type":"error","error":{…}}` 双信封 | `test_retry.py::test_upstream_error_double_envelope_extracts_inner` |
| 6 | 400 "Model is unavailable" 可重试 | `test_retry.py::test_400_model_unavailable_*` |
| 7 | system 消息任意位置/多个要折进官方 prompt | `test_gateway_translation.py::test_split_system_*` |
| 8 | `opencode/` 前缀模型名 | `test_gateway_translation.py::test_normalize_model_*` |
| 9 | db 热写锁 → 拷 db+wal+shm | `test_credentials.py::test_hot_db_*` |
| 10 | SSE 解码边界(多行/尾刷/无空格) | `test_sse.py` 全文件 |
| 11 | tool_calls 按 index 增量合并 | `test_gateway_translation.py::test_non_stream_tool_calls_*` |
| A | **新发现**:流式错误路径解包 3 元组进 2 个变量 → 每次流式重试耗尽都 `ValueError` | `test_retry.py::test_stream_exhausted_retries_emit_sse_error` |
| B | **新发现**:`_upstream_error` 吃标量/数组 JSON → `AttributeError` | `test_retry.py::test_upstream_error_non_dict_json_falls_back_to_text` |
| C | **新发现**:`type: ""` falsy 穿透 | `test_retry.py::test_upstream_error_empty_type_defaults` |
| B3 | **新发现**:发送侧 `_sse` 里 `\x85`/`\u2028`/`\u2029` 被行分离器撕坏事件 | `test_sse.py::test_sse_emitter_escapes_line_boundary_chars` |
| A2/3 | **新发现**:`messages:"hello"` / `model:5` 直接 500 | `test_wire_shape.py::test_truthy_non_list_messages_rejected_with_400` |
| A4 | **新发现**:直调 `chat(extra=…)` 可覆盖 `stream`/`tools` 破门禁 | `test_wire_shape.py::test_direct_chat_extra_cannot_overwrite_protocol_keys` |

## 2. Session ID / identifier.ts

| 规矩 | 裁定 | 说明 |
|---|---|---|
| 解码时间戳 = `ms mod 2**36`,窗口检查必须模 2^36 | **proven** | 48 位掩码吃掉 `ms*4096` 的高 12 位;`test_decoded_ms_equals_now_mod_2_36` 精确相等(±1ms) |
| ID 格式 `ses_` + 12hex + 14 base62 | **proven** | `SES_RE` |
| 同 ms 内 counter 递增 → 12 位 hex 严格递减 | **proven** | 冻结 ms 突发 100 个 |
| ms 变化 → counter 复位 | **proven** | |
| 时钟回拨 → 复位,无 2^36 环绕垃圾 | **proven** | NTP 回拨 500ms 精确 |
| 0xFFF 溢出伪造 +1ms;漂移有界 | **proven,比预期紧** | 溢出戳 1 个 id 后,下一次铸造命中 `now < _last_time` 回拨分支 → **任意突发漂移 ≤ 1ms**(不是 ceil(N/4095));伪未来 id 数 = `N // 4096` |
| 模块级 `_last_time/_counter` 跨实例共享 | **proven 无害** | 单进程内全局严格递减序列;只有多进程才可能分叉 |
| 四个 session 头 == 铸出的 sid(门禁只查其中三个) | **proven** | |
| `x-opencode-project` 当且仅当 project_id 为真值 | **proven** | `""` 算缺席 |
| `traceparent` = `00-<32hex>-<16hex>-01`,`b3` = `<32hex>-<16hex>-1-<16hex>`,共享 trace id | **proven** | |
| gzip 头与 body 一致,gunzip == 逻辑 body,unicode 不转义 | **proven** | CJK/emoji 原样 |

## 3. 门禁(wire 形状)

| 规矩 | 裁定 | 说明 |
|---|---|---|
| R1–R6 全过(铸造请求满足本地再编码) | **proven** | `test_gate_conformance_end_to_end`:full/lite 工具 × project/无 × 流式/非流式,`violations() == []` |
| 客户端 body 键破不了门禁(白名单只有 5 个采样键 + mct) | **proven** | 键集有界测试 + hypothesis 30 例恶意键 fuzz |
| mct 不能覆盖 `stream`(dict 载荷骑自己键;0/False 省略) | **proven** | `max_tokens: 0` 单独出现 ≡ 未设(0 是 falsy) |
| `extra` 协议键保护 `{model,messages,tools,stream,stream_options}` | **proven**(A4 修复后) | 直调 `chat` 也翻不动 |
| UA 原样透传 | **proven(客户端侧)** | 哪些 UA 破 R2(≤3 段/空格/>4 段)是**本地 UA_RE 读法,服务端是 assumption** |
| 工具集精确:full=11 个官方工具,lite=`{read}` | **proven** | |
| `messages`/`model` 类型错误 → 400,不到上游 | **proven**(A2/3 修复后) | |

## 4. SSE 解码器(`sse_events`)

| 规矩 | 裁定 | 说明 |
|---|---|---|
| 往返:线格式 chunk ↔ 解码列表,序+JSON 相等 | **proven** | fuzz |
| `[DONE]` 终止;其后事件忽略;`strip()` 容忍空白;大小写敏感(`[done]` 走 malformed-skip 继续) | **proven** | |
| 无 `[DONE]`/无尾空行结束的流,缓冲尾巴仍产出 | **proven** | 尾刷按段拼接(B2 修复后) |
| malformed JSON / 空 data 静默跳过,流继续 | **proven** | |
| `event:`/`id:`/`:` 注释行忽略 | **proven** | |
| CRLF 存活 | **proven** | `rstrip("\r")` |
| 多行事件以 `"\n".join(buf)` 重组(仅当每行都带 data 前缀且有空行终止) | **proven** | |
| `data:` 冒号后 0 或 1 个空格(SSE 规范) | **proven**(B1 修复后) | 原实现要求恰好一个空格,规范合法的无空格帧被丢 — 反例已修 |
| 尾部多行事件重组 | **proven**(B2 修复后) | 原尾刷逐行解析,多行事件全丢 — 反例已修 |
| 内容含 `\x85`/`\u2028`/`\u2029` | **counterexample(残留)** | httpx 行分离器在解码器看到帧之前就按这三个字符切行。**发送侧已修**(`_sse` 转义);**上游方向**(upstream 发裸这三个字符)仍会撕帧 — 上游若官方转义则无感,概率低 |
| 原始字符串 chunk 逐字发出 → `'null'` 解码成 `None` | **proven** | `sse_body` 无法预知 |

## 5. 翻译层(`_translate_chunk` / `_non_stream` / split_system)

| 规矩 | 裁定 |
|---|---|
| role/content/reasoning_content/tool_calls 透传;`content:""` 保留(`is not None`),`None` 省略 | **proven** |
| usage-only chunk → `choices: []` + usage;两者皆无 → 丢弃(None);两者都有 → 都留 | **proven** |
| id/object 盖网关戳;`model`/`created` 在 **falsy**(含 `""`)时回退 | **proven** |
| content delta 精确拼接;全空 → `content: None` | **proven** |
| reasoning 独立累积,不泄漏进 content | **proven** |
| tool_calls 按 index 合并:name/args 追加、id 后到覆盖、输出按 index 排序、缺 index → 0 | **proven** |
| `finish_reason` 取任何 truthy chunk,默认 `"stop"` | **proven** |
| usage 从 usage chunk 提升;缺席则键不存在 | **proven** |
| split_system:任意位置、多个、str 或 list-of-parts(只取 `type=="text"`)、空内容双侧丢弃、`"\n\n"` 连接保序 | **proven** |
| build_messages:恰好一个 system 在首位;客户端文本尾随;`<env>` + `Working directory:` 在场(R6) | **proven** |
| `normalize_model`:剥恰好一个前导 `opencode/`,大小写敏感;`""`/`"opencode/"` → 400 且不打上游 | **proven** |
| `session_for`:按**首条 user 消息**粘滞(sha1 前 16);system 前缀忽略;list content 经 `_msg_text` | **proven** |
| `_sessions` 永不驱逐 | **assumption** | 内存只随会话数增长,无淘汰 — 长驻进程留意 |

## 6. 凭证(credentials)

| 规矩 | 裁定 | 说明 |
|---|---|---|
| 行过滤 `integration_id='opencode' AND active=1 ORDER BY time_updated DESC LIMIT 1` | **proven** | 错的 integration/active=0 → None;并列按时间戳两种插入序都对 |
| db 文件不存在 → None 不抛 | **proven** | |
| env 覆盖需要 **同时** 有 ACCESS_TOKEN+ORG_ID;单给 token 回落 db | **proven** | env 凭证无 refresh/record/db 簿记 |
| `expired`:None 永不过期;恰在 `now+60s` 边际翻转 | **proven** | 边界 + hypothesis 分带 |
| 刷新线格式:`POST {server}/auth/device/token`,`{grant_type:"refresh_token", refresh_token, client_id:"opencode-cli"}` | **proven** | |
| 非 200 → False,零字段变更 | **proven** | 先查状态后赋值 |
| 响应缺 `refresh_token`/`org_id` → 保旧(`or` 语义) | **proven** | |
| 无 refresh_token → False 且**不碰网络** | **proven** | handler 一碰就炸 |
| `save()` 仅当 record_id 且 db_path 存在;不创建文件 | **proven** | 4 路参数化 |
| `save()` 并入 `_raw_value`:未知顶层+metadata 键存活;戳 `server`/`orgID`;升 `time_updated` | **proven** | 桌面端共存一致性的关键 |
| 热 db:拷 db+wal+shm 到临时目录;写锁不挡;未提交不可见、已提交可见 | **proven** | WAL 与 delete-journal 两种模式 |
| `project_id` = project 表首行(rowid) | **assumption** | 单行场景已测;多行未验 |

## 7. 重试 / 错误信封(open_upstream / _upstream_error)

| 规矩 | 裁定 | 说明 |
|---|---|---|
| 401/403 第 0 次:先 db 重读,token 变了才换;否则 oauth 刷新;重试沿用粘滞 session、不 sleep | **proven** | `load_credential` 恰好调用一次 |
| 403 ≡ 401 | **proven** | |
| 可重试集 `{408,425,429,500,502,503,504}` + 含 "Model is unavailable" 的 400 | **proven*** | 429/400/5xx 实测;**408/425 只验了集合成员**(assumption) |
| 至多 3 次;backoff `sleep(1.0+attempt)` → [1.0, 2.0] | **proven** | |
| 普通重试每次换新 session id;401 恢复路径不换 | **proven** | |
| 状态钳制:`<500` 透传,否则 502 | **proven** | 500/502/503/504 |
| 起始过期凭证 → 首聊前刷新;轮换后不再重复刷 | **proven** | |
| 401 耗尽后错误文本在 `resp.aclose()` 后仍可读 | **proven** | MockTransport 流容忍 close 后 `aread()`;**真流未必 — assumption** |
| 流式重试耗尽 → SSE `data:{"error"}` + `[DONE]` | **proven**(bug A 修复后) | 原实现 3 元组解包进 2 个变量必炸 |
| 流式重试**成功**路径正常 | **proven** | |
| `{"error":{message,type}}` → 提取,`code` 镜像 `type` | **proven** | |
| 双信封 `{"type":"error","error":{…}}` → 内层优先 | **proven** | |
| 纯文本 → `message=text[:500]`,无 `code`;空文本 → `"upstream {status}"` | **proven** | |
| `{"error":null}`/`{}` → message = 原始 JSON 文本(恒非空) | **proven** | `j.get("error") or j` 回落 |
| 非对象 JSON(标量/数组)→ 文本回落不炸 | **proven**(bug B 修复后) | |
| truthy `type` 恒成立 | **proven**(bug C 修复后) | `""` 回落 `"upstream_error"` |
| fuzz 安全类 → dict、truthy str message+type、不抛 | **proven** | 150 例 |

## 8. 残留 counterexample / assumption 汇总

1. **SSE 上游方向 NEL/LS/PS**:upstream 发裸 `\x85`/`\u2028`/`\u2029` 会撕帧(httpx 在解码前切行)。发送侧已修;上游方向未修 — 官方客户端若同样裸发,官方解码器怎么活的就怎么活,无从复刻。
2. **`_sessions` 无淘汰**:内存随会话数线性增长。
3. **408/425 可重试**:集合成员,未活体复现。
4. **401 耗尽后 post-close `aread()`**:MockTransport 性质,真流行为未证。
5. **project 表多行**:取首行的读法未在多行下验证。
6. **UA 哪些值破 R2**:本地 UA_RE 读法;服务端真规则是 §4 二分实验的近似。
7. **门禁 6 条本身**:本地再编码,活体证据在 provider-protocol.md §4。