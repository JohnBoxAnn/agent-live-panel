# Agent Live Panel wire protocol · agent_panel.v1

本文是其他 Agent、游戏运行时、语音转写器接入独立面板的稳定约定。多 Agent 实现契约见 [MULTI_AGENT_CHANNELS.md](MULTI_AGENT_CHANNELS.md)。

> **当前服务 0.1.1**：`/health` 返回 `service:"agent-live-panel"`、`version:"0.1.1"`、`protocol:"agent_panel.v1"`。线路协议名保持 `agent_panel.v1`；`agent_id`、`agent_name`、`parent_agent_id` 与相关读取字段均为向后兼容的 additive 扩展，旧生产者无需改动即可继续发布到 `@legacy`。模式事件由新服务写为 `agent.panel/system.mode`，旧来源 `nitrogen.panel/system.mode` 的事件仍按兼容规则显示。

> **信任边界**：这是本机单用户面板，读写共用一个本机 bearer token。身份和父子字段由写者自报，服务与客户端校验格式、回显和父子一致性，提供的是**可信本机写者之间的逻辑隔离，不是凭证级安全**。持有 token 的写者仍可声明任意合法身份、读取未过滤的全局数据；不要把 `agent_id` 过滤当作授权控制或多租户边界。

## 发现、鉴权与能力

- 默认 loopback `http://127.0.0.1:32178`；实际端口在 `%LOCALAPPDATA%\AgentPanel\service.json`（或 `AGENT_PANEL_HOME`）。
- `GET /health` 无需鉴权，返回服务名、版本、PID、端口、uptime、`events/active_states/max_seq`，以及机器可读能力：
  ```json
  {"features":{"agent_identity":true,"agent_registry":true,"identity_echo":true,"agent_filters":["snapshot","events","stream"],"dsh_session_follow":true}}
  ```
  `/health` 不返回 Agent 目录、名称或身份列表。其他接口用 `Authorization: Bearer <write_token.txt内容>`；不要把 token 放进公开事件或日志。
- 传输 HTTP/1.1 JSON UTF-8；SSE 为标准 `text/event-stream`。旧服务会静默忽略未知顶层字段，因此显式身份发布必须核对响应回显；不匹配按不支持/失败处理，不能只看 HTTP 2xx。

## 事件候选字段

| 字段 | 必填 | 规则 |
|---|---|---|
| protocol | 否 | 必须 `agent_panel.v1`（省略时默认） |
| source | 是 | `^[a-z][a-z0-9_.-]{1,63}$`，例如 `dsh.agent`、`deepseek.strategy`、`nitrogen.game`、`voice.stt` |
| channel | 是 | 同上；这是公开**主题**，如 `agent.activity`，不是渲染器的 Agent 本地频道 |
| kind | 否 | `event`（默认，时间线）或 `state` / `message`；`state` 按身份、来源、主题、槽位最新覆盖 |
| slot | 否 | `main` 默认；同身份同来源同主题可多槽，如 `partial/final`、运行看门狗的 `runtime` |
| agent_id | 否 | 稳定公开的不透明 Agent 实例键，见下节；缺失或 `null` 归入内部保留值 `@legacy` |
| agent_name | 否 | 仅展示；字符串，去首尾空白并压缩空白，规范化后 ≤120 字符；允许改名 |
| parent_agent_id | 否 | 直接父 Agent 的合法非 legacy `agent_id`；只能搭配显式合法 `agent_id`，不能为自身或 `@legacy` |
| title | 否 | ≤160 字符公开短标题 |
| text | 否 | ≤1200 字符公开文本；title/text/data 至少一个非空 |
| data | 否 | 纯 JSON 对象 ≤32KiB，嵌套 ≤5、数组 ≤100；禁止私有/凭据键 |
| visibility | 否 | 只能 `public`；`private`/secret/raw thinking 一律 422 |
| priority | 否 | `low|normal|high|critical`，默认 `normal` |
| ttl_ms | 否 | 20..86400000；过期 state 不进快照，历史仍保留到环形修剪 |
| correlation_id | 否 | ≤128 字符，关联同一公开任务的多个来源 |
| client_time_ms / event_id | 否 | 客户端参考时间 / 幂等展示 ID；服务用自身接收时间和 `seq` 为权威 |

`root_agent_id`、`depth`、`children` 只能由服务从持久注册表派生；客户端在发布或心跳中携带它们（即使为 `null`/空数组）返回 422。未在协议声明中的未知顶层字段会被忽略而不落库，不能依赖白名单自动透传。禁止 `data` 键（不分大小写，递归）：`reasoning, chain_of_thought, chain-of-thought, thinking, hidden_reasoning, raw_prompt, raw_completion, authorization, password, secret, token, api_key`。简短的公开 `rationale` 或中文“公开判断依据”可以发布，但不要转储私有思维过程。

### 身份字段（v1.14 additive）

- `agent_id`：DSH 使用 `Agent.id`（稳定 SessionId），显示名绝不作为键。必须匹配 `^[A-Za-z0-9][A-Za-z0-9_.:@+/=-]{0,127}$`。仅缺失或 `null` 归为内部保留值 `@legacy`；显式 `"@legacy"`、空串、纯空白、非法字符、非字符串均 422。其他生产者必须提供自己的稳定不透明实例键，不能冒用名称或显示文本作键。
- `agent_name`：只用于展示；非字符串 422，规范化后超过 120 字符 422，空/纯空白规范为 `null`。可在后续带身份的发布/心跳中改名，同名不保证唯一，不能用于去重、队列键、选择或路由。`agent_name`、`parent_agent_id` 不参与内容哈希。
- `parent_agent_id`：直接父关系。省略或 `null` 表示本次未声明父级；不能与缺失/`null`/`@legacy` 的 `agent_id` 搭配（422）。允许前向引用（父尚无事件或尚未注册）、允许父自身尚未出现；自指在格式/身份校验阶段返回 422。服务派生根、深度和孩子列表，不接收客户端权威值。
- **身份不是渲染频道主题**：`source` 是生产者/适配器，`channel` 是主题，`agent_id` 才是 Agent 实例。渲染器的 Agent 本地频道按 `agent_id` 切分；`agent_panel_publish.channel` 与 `/api/v1/mode` 都不能选择或切换用户正在看的 Agent 频道。

## 父子绑定：首绑不可改、缺省按清空、拒绝环

- 非 legacy 身份在首次合法发布或心跳时写入 SQLite 的持久 `agents` 注册表（`agent_id/name/title/fallback_title/parent/first_wall_ms/last_wall_ms`）。`title`/`fallback_title` 只由 v1.15 的 DSH 会话上下文写入，是展示标签，不参与身份、哈希、父子或路由；没有标题的旧客户端与数据保持原回退。关系不随事件 TTL、快照淘汰、环形修剪或重启消失；每次读取由当前注册表派生 `root_agent_id/depth/children`。
- 首次提供一个合法且非 `null` 的 `parent_agent_id` 即完成绑定；此前若该身份只以根出现，也允许后来完成**首次**绑定。重复携带相同父级是幂等操作。
- **绑定后，后续每一次带该身份的事件发布和心跳都必须带同一个 `parent_agent_id`。** 换父、清空或省略父级（`parent_agent_id:null` 与完全不传等价）均返回 HTTP **409**，响应 `{"ok":false,"error":"...","code":"agent_parent_conflict"}`。不能靠省略字段保持既有父级；名字仍可合法改名，但必须同时带原父级。
- 拒绝会成环的绑定，包括间接环和先前向声明父级、再由未来父级反向认领形成的环，返回 HTTP **409**；直接自指是静态 422。前向引用本身合法，未被引用的父尚无注册项时仍可先保存子级关系。
- 冲突/拒绝是原子的：不写事件、不占或推进 `seq`、不改名字/父级、不刷新去重时间或 `duplicate_count`，心跳也不得改动 presence。旧 `@legacy` 数据不注册为真实 Agent，可正常读写旧事件。
- DSH 插件只为 `session.header.origin === 'subagent'` 的真实子代理声明 `parent_agent_id = header.parentSession`，并记忆已观察到的父级，之后自动重发同一值。普通顶层、fork/side/rewind 等仅有 `parentSession` 字段的会话不据此建立父子关系。

## 通道语义

协议 `channel` 是主题命名空间，可扩展；常用约定：

- `game.action`：游戏运行时公开的刚刚完成/正在执行/下一步和实际执行摘要。
- `game.plan`：DeepSeek 公开动作表摘要、`public_intent`、续约/排程计数。
- `game.strategy`：战略层公开判断；`provenance` 标明来源（模型公开字段/战略脑/历史摘要等），不要伪装实时。
- `game.control`、`game.tactics` 和 `strategy.intent` 是兼容别名，分别按 `game.action`、`game.plan` 和 `game.strategy` 归类显示。
- `agent.activity`：Agent 正在做；`agent.plan`：公开下一步；`agent.result`：已完成结果；`agent.rationale`：可公开的判断依据摘要（仅协议可选，正常信息流不展示，Debug 可诊断）。
- `voice.transcript`：语音转写稳定文本；`voice.partial`：说话中的临时文本，建议 TTL 1500–5000ms。
- `system.health`：可选来源状态。

## 发布

```http
POST /api/v1/publish
Authorization: Bearer …
Content-Type: application/json

{"protocol":"agent_panel.v1","source":"voice.stt","channel":"voice.transcript","kind":"state","slot":"final","title":"实时语音转写","text":"请帮我看看当前战况。","priority":"normal","ttl_ms":10000}
```

上例无身份，服务响应事件归一化为 `agent_id:"@legacy"`、`agent_name:null`、`parent_agent_id:null`。带身份的 DSH 风格示例：

```json
{"protocol":"agent_panel.v1","source":"dsh.agent","channel":"agent.activity","kind":"event","agent_id":"session-child-123","agent_name":"lead/researcher","parent_agent_id":"session-root-000","text":"正在核对发布回显。"}
```

成功新建返回 **201**：`{"ok":true,"deduplicated":false,"event":{…,"seq":N,"received_wall_ms":…,"content_hash":"<sha256>","agent_id":"...","agent_name":"...","parent_agent_id":...}}`；去重命中返回 **200** 与 `deduplicated:true`。非法身份/可见性/派生字段/载荷返回 **422**；父子冲突或成环返回 **409** 且 `code:"agent_parent_conflict"`；`event_id` 重复 422；鉴权失败 401。事件的 `agent_id/agent_name/parent_agent_id` 始终出现在响应、快照、事件列表与 SSE 事件中；当前注册表的改名和已绑定父级会覆盖发布时的展示值。

## 内容哈希与近期去重（v1.3；v1.14 身份扩展）

- 每次发布由服务计算稳定 **SHA-256 `content_hash`**（64位小写 hex）。输入为 `source`、`channel`、`kind`、`slot`、`title`、`text`、稳定化的 `data`，以及**仅非 `@legacy` 的规范化 `agent_id`**；键排序、紧凑 JSON。`@legacy` 保留身份引入前的旧摘要，使旧库/旧客户端无缝续用。**不参与哈希**：`event_id`、`protocol`、`client_time_ms`、`priority`、`ttl_ms`、`correlation_id`、接收/过期时间、`agent_name`、`parent_agent_id`，以及 `data` 中已知会自然变化的时钟/计数器键（`timestamp/time/ts`、`elapsed*`、`uptime*`、`age*`、`heartbeat*`、`tick*`、`poll_count`、`created_at/updated_at/generated_at/observed_at/...`，递归处理）。所以同一 Agent 换 `event_id`/客户端时间/耗时字段或仅改名仍同哈希；不同 Agent 相同正文因身份不同得到不同哈希和不同 `seq`。
- 服务把哈希存入 SQLite（旧库启动时自动加列并回填，旧行成为 `@legacy` 且保留原哈希/时间/序号）。`PanelStore.append` 默认**滑动去重窗 30,000ms**：去重查询同时要求 `WHERE agent_id=?` 与相同哈希、未过期且窗口内最近出现。命中时不 INSERT、不增加 `seq`、不产生新事件/SSE，只刷新匹配行的 `last_seen_wall_ms`（严格单调递增）并把非空 TTL 延到 `now+ttl_ms`、`duplicate_count+1`。返回 HTTP 200：`{"ok":true,"deduplicated":true,"event":{…原始 seq/received_wall_ms/…,"agent_name":"当前展示名"}}`。`POST /api/v1/publish` 对新事件仍返回 201 与 `deduplicated:false`。重复不增加 `/health.events` 或 `max_seq`；旧 `@legacy` 同内容仍与旧摘要匹配，但不会与任何真实身份互相去重。
- **原始接收时间不变**：匹配行保留第一次被接纳的 `received_wall_ms` 和 `seq`，只更新 `last_seen_wall_ms`/`duplicate_count`。普通消息始终按服务原始 `received_wall_ms` 计算年龄并驱动表现层，重启渲染器/切换模式/更新名字不会重置。看门狗自动通用脉冲被去重后刷新只续活性；渲染器按 `(agent_id, seq, 接受刷新时间)` 区分每频道的可见 occurrence：仍处于 `holding` 的原地刷新，不重置年龄/入场/TTL；已进入 `ttl_fading` 的不被刷新复活，仍继续淡出。被挤出或彻底退出后忘记该频道游标，下一次接受刷新才以新的 `last_seen_wall_ms` 为年龄锚点重新入场。活跃恢复游标与已退场水位只保存在本机 `renderer_motion.json`（v2 按频道映射；`watchdog_resume` / `watchdog_retired`），不改写服务事件字段。淡出或退出后的旧快照行受退场水位约束，模式重建或渲染器重启不能把同一 occurrence 重新接纳；只有严格更新的 accepted `last_seen` 才可入场。过期记录不会因重复发布被复活。
- 水合或模式重建时，各频道内部队列、显示、TTL 与最旧挤出均按有效年龄锚点从旧到新排序；若看门狗是可视最旧卡，下一条真实报告会挤出它并清除其恢复游标。持续重复的同一状态在活跃窗口内一直保留在原行；静默超过窗口后同样内容才可作为新发生再次接纳。
- `data` 里把耗时/时间戳当内容填充无意义：这类字段被哈希忽略；Agent 文本本身也不应写“已持续 N 秒”。面板只显示服务相对时间。运行时看门狗当前只发固定文案 `正在处理当前任务。`，去重后只刷新活性/TTL；若生产者需要新事件，必须提供真正不同的公开内容，而不是改 `event_id` 或时间字段。
- 显式汇报工具把 `deduplicated` 与命中时 `matched_seq` 返回给调用方/看门狗；看门狗不会让重复消息重置有意义汇报的节拍，也不会把仅匹配到本回合之前 seq 的旧 `completed` 当作本回合终态确认（仅本回合已记录的 accepted seq 可证明成员关系）。

## 读取、快照与身份过滤

所有读取接口继续支持不带参数的全局旧视图；`GET /api/v1/snapshot`、`/api/v1/events`、`/api/v1/stream` 均额外接受单个可选查询参数 `?agent_id=<合法 id 或 @legacy>`。过滤值必须是非空合法身份（`@legacy` 仅可读，不能作为显式发布值）；空串、空白、非法字符、重复参数返回 **422**。过滤在 SQL/构建视图时先于 `limit`、recent 上限与频道容量生效，其他身份的穿插事件不会挤占结果。显式过滤时响应对象顶层回显 `"agent_id":"<请求值>"`（`snapshot`、`events` 及 SSE 初始快照帧）；不带参数不生成该回显。

- **`GET /api/v1/snapshot`**：
  - `states`：每个 `(agent_id, source, channel, slot)` 的最新未过期 state；不同 Agent 相同来源/主题/槽位互不覆盖。过期 state 不出现，历史行仍在事件日志直到修剪。
  - `recent`：全局最近的非 state（`event/message`）事件，最多 `snapshot_recent` 条，默认 24；不带过滤时仍是旧的全局桶，可能被某个繁忙身份挤出其他身份的报告。
  - `agent_recent`：**v1.14 新增的按身份公平桶**，`{agent_id: [事件…]}`，每个身份独立保留最近最多 `snapshot_recent` 条（默认 24）未过期非 state 事件，桶内按 `seq` 升序；没有该身份的非 state 事件则不出现键。它不替代全局 `recent`，而是让渲染器从快照恢复每个 Agent 的近期报告（即使全局 `recent` 已被别的身份占满）。渲染器合并 `states`、`recent`、`agent_recent`，按 `event_id`/`seq` 去重并排序后再按身份分流，不重复计数。
  - `agents`：**列表**，仅含已注册的非 legacy 身份，按 id 排序。每项至少含 `id`（与 `agent_id` 同值，两个键都提供）、`name`、`title`、`fallback_title`、`parent_agent_id`、`root_agent_id`、`depth`、`children`、`online`、`presence`、`first_wall_ms`、`last_wall_ms`；`title`/`fallback_title` 在旧服务或未同步时为 `null`。`root/depth/children` 由持久注册表实时派生；前向引用的父尚无目录项时仍作为该链顶的 root 计算深度。带 `agent_id` 过滤的快照只保留所选身份的目录项，但树字段仍按全量注册表计算；未知合法 id 返回空作用域但仍回显 id。
  - `current_session`：**v1.15 新增**。DSH 主视图当前 Session 的 `{agent_id,revision,observed_wall_ms,name,title,fallback_title}`，或 `null`。`revision` 是持久单调整数，仅在 `current_agent_id` 改变时加一；标题改名、同一选择的重复上报不会增加，也不会写事件或推进 `seq`。带 `agent_id` 过滤的快照仅当过滤身份就是当前会话时返回它，否则 `null`，避免跨身份泄露当前选择。它是展示/跟随上下文，不是新的授权或发布身份，也不影响 `agents[].online`（没发言的当前占位频道仍可离线）。
  - `sources`：保留按 `source` 聚合的旧形状，含最近写入、主题、计数与在线状态；过滤时只统计该身份相关事件/心跳。`presentation` 为当前全局模式租约。事件行均带 `agent_id/agent_name/parent_agent_id` 及当前注册表的展示名/父级。
  - `seq`：SQLite 整个事件表的 **MAX(seq) 高水位**，包含已过期但仍留存的行，与 `agent_id` 过滤无关；用于新 SSE 连接的全局游标。它不等于活跃条数。另含 `server_time_wall_ms`、`protocol`。已知限制：快照每个身份最多扫描保留日志并截取每桶 24 条非 state，不承诺无限历史重建。
- **`GET /api/v1/events?since_seq=N&limit=500&agent_id=...`**：增量重放持久历史，`seq > since_seq`；`limit` 默认 500、夹在 1..1000。指定身份时在 SQL 中先 `WHERE e.agent_id=?` 再 `LIMIT`。每行含身份、`content_hash/last_seen_wall_ms/duplicate_count`；去重命中的重复不新增行，重放不会重复推送。`last_seq` 是最后返回的事件 seq，无事件时为请求的 `since_seq`（不是全表高水位）。显式 `since_seq` 可按保留日志重放已过期行；显式身份过滤时同样包含所选身份的过期历史行。
- **`GET /api/v1/stream?since_seq=N&agent_id=...`**：标准 SSE。未带 `since_seq` 时先收一帧 `event: snapshot`，其数据是过滤后的快照（过滤请求含顶层 `agent_id` 回显），随后以该快照 `seq`（全表高水位）为游标，只推送之后满足同一过滤的新事件；已过期历史不会因新连接自动重放。显式 `since_seq` 跳过初始快照，按该游标重放/续传所选身份的留存历史。之后每个新事件为 `id: seq\nevent: update\ndata: <事件 JSON 自带 agent_id>\n\n`；更新帧没有额外包装或回显字段。1 秒心跳为注释行 `: keepalive`，不带身份也不耗 seq。同一连接的过滤在每一页增量持续生效，其他身份的事件不会泄漏。
- 在线心跳不进入 `/api/v1/events` 或 SSE、不消耗 seq；没有事件时也可有心跳身份（`sources.channels:[]`），若同时有新消息，以两者中较新时间为在线依据。UI 不把“在线源数量”当作任务成功指标。

## DSH 当前会话与标题同步（v1.15）

- `POST /api/v1/session-context`，需要与发布相同的本机 bearer token。请求是 `{"current_agent_id":"<Agent.id或null>","sessions":[{"agent_id":"<Agent.id>","title":"DSH标题或null","fallback_title":"可读回退或null","parent_agent_id":"可选的合法非legacy父id"}],"view_ready":true|false}`；Host 只接受最多 200 条会话和 120000 字节的请求体，重复 id/非法 id/自指父级/`@legacy` 当前身份等返回 **422**，父级改绑或成环返回 **409** 且事务原子回滚。Web Client 按 UTF-8 字节预算优先保留当前会话与近期会话，避免长标题超限。返回 `{"ok":true,"current_agent_id":...,"revision":N}`。这不是消息发布：不写 events、不增加 seq、不刷新 presence；`title`/`fallback_title` 空白或非字符串被忽略，最多保留 120 字符，并保留此前已知值。
- 同步只更新**已存在**的 Agent 标题，另外仅对 `current_agent_id` 尚不在目录时创建一个占位频道（`name` 用回退/标题/“当前会话”，`online:false`）；不会为 DSH 历史中所有未用面板的会话制造空频道。`current_agent_id` 为 `null` 且 `view_ready:true` 表示 DSH 列表已就绪但没有主视图选择：清空旧 current 并递增 revision（若原已为空则不变）。`view_ready` 缺失/`false` 的旧式 null 请求只同步标题，不改变当前选择，因此初始化中的空 `pending` 列表不会误清。首次合法当前选择得到 `revision:1`，之后每次真正切换或显式清空递增。指向未注册父级允许先保存关系；已绑子级换父/清除由 409 拒绝。后续普通发布/心跳仍按原父子规则带同一父级。
- DSH Host 插件通过 DSH 自己鉴权的同源路由 `/agent-panel/session-context` 转发；面板 token 只在 Host 进程读取，浏览器 Client 不接触。Host 仅保留合法 SessionId、标题、回退与父级并限制 200 行/120000 字节；`current_agent_id` 由 DSH `mainView` 保留计数得出，真实标题来自 `ctx.sessions.list.byId[].title`，没有标题时用 `blank → 新会话`、`displayTitle`（异于 id 时）或子代理的运行时名称；不会把裸 UUID 当标签。
- `GET /api/v1/snapshot` 与 `/api/v1/stream` 初始快照带 `current_session`；选择/标题同步本身不产生 SSE 增量（渲染器每 0.2 秒轮询 snapshot）。历史事件中的 `agent_name` 仍是发布时/注册表名称；单个频道的可见名称由快照 `title → fallback_title → name → Agent <短id>` 派生，`title` 不写回既有事件字段。

## 在线心跳（v1.2；v1.14 按身份隔离）

```http
POST /api/v1/heartbeat
Authorization: Bearer …
Content-Type: application/json

{"source":"dsh.agent","state":"running","agent_id":"session-root-000","agent_name":"lead"}
```

- 可选顶层身份字段与发布同规则、同校验：缺失或 `null` 的 `agent_id` 归 `@legacy`；显式合法非 legacy 身份首次心跳即注册持久目录并受同一父级首绑规则约束。绑定后的子级心跳也必须带相同 `parent_agent_id`；省略/`null` 是清空请求，返回 409。冲突/成环不改变目录或 presence。422/409 不计成功心跳。
- `state:"running"` 在内存中刷新 `(agent_id, source)` 键的活跃时间，默认 5 秒新鲜；返回 `{ok:true,source,state,wall_ms,ttl_ms:5000,agent_id,agent_name,parent_agent_id}`，身份是注册表生效值，必须回显校验。`state:"idle"` 只清除该 `(agent_id, source)` 键；同来源另一 Agent 或同 Agent 另一来源的在线状态不受影响。停止发送后 5 秒自然过期；presence 不持久，服务重启只保留持久注册表/父子关系，不保留在线状态。
- `GET /api/v1/snapshot.agents[]` 中某身份的 `online/presence` 由该身份近期事件或任一来源的新鲜 running 心跳汇总；`idle` 只清对应来源。`sources[source]` 保留旧聚合形状：同 source 下任一身份仍有新鲜 running 心跳，该 source 就仍为 running/online，不会因另一身份 idle 被清掉。`@legacy` 心跳可维持旧 `sources` 在线汇总，但不注册真实 Agent，不出现在 `agents` 目录。
- 心跳只更新在线字段，不代表任务完成，不证明每句进度真实——终态必须另有显式结果；它不写 SQLite 事件、不发 SSE、不改消息文字或 seq。

## 呈现模式租约与本地 Agent 频道

- `GET /api/v1/mode` → `{mode,default:"agent",available:["debug","agent","concise"],active_lease_id,leases}`。`available` 是当前构建启用的可选模式列表；公开版只包含上述三项。
- `POST /api/v1/mode/request` → `{mode,requester,ttl_ms}`。requester 为 2..64 字符 `[a-zA-Z0-9_.-]`，ttl_ms 整数 1000..86400000。返回 `lease_id/active_mode/presentation`。每个 requester 一条 live lease，新请求替换自己的旧请求；不同 requester 按最新请求生效。
- `POST /api/v1/mode/release` → `{lease_id}` 或 `{requester}`。移除后回落到仍存活的最新请求，没有则 `agent`。
- 请求模式或实际释放有效租约会写入 `agent.panel/system.mode` 公开事件（无真实 Agent 身份，属于 `@legacy` 存储桶，但来源不是 `dsh.agent`，不归入任何 Agent 本地频道），snapshot 包含全局 `presentation`。租约到期在下一次访问时被清理并直接回落到仍有效的模式，**不会额外写事件**。服务重启先回到默认 `agent`，不持久旧租约；事件历史仍保留。
- **模式与 Agent 频道正交**：可用模式（以 `/api/v1/mode.available` 为准）是服务端租约，决定显示语义；Agent 频道是渲染器本地显示切片，持久化为本机 `renderer_ui.json.agent_channel`。除了用户在界面选择，v1.15 起渲染器还会在 `channel_selection_explicit:false` 时跟随 `current_session`（经 DSH mainView 上报）；没有模式/频道切换 API 或 DSH 工具参数可代替用户改工具身份。切频道不请求、不释放、不改写模式租约，也不改变生产者发布去向。
- **模式筛选**：`debug` 读取最近 9 条公开事件并逐条显示为独立诊断卡片（序号、来源/频道、身份、状态、接收时间、相对时间与换行正文；空间不足时标注剩余字数）；`agent` 与 `concise` 的显示队列规则见下一条。
- 频道与展示：有多个实际 Agent 频道且当前为 Agent 模式时，控制列在收起、模式按钮下出现第三个本地频道按钮；点击打开按父子树排布的菜单（`*`/全部、根、缩进子级，重名用短 ID 消歧，状态点，每页 5 项分页），模式菜单与频道菜单互斥。只有一个实际频道或旧数据时保持原两按钮、无身份标签的外观。非 Agent 模式不显示频道按钮，只展示对应模式的全局视图。
- 信息流：正常模式只渲染实际收到的公开消息。Agent 每队列最多三格；**简洁视图最多 3 张**，每张是两行紧凑摘要（仅文字+色调竖条，无标题/Agent 名/年龄行，**保持满对比不随年龄变暗**）。简洁 lane 的有效容量为 **3** 且不设置 Agent 的 12 秒 TTL：未满3张时新消息加入而不会让旧卡立即退出；每次新到达都会把所有非最新旧卡的共享保留截止续到 `now + concise_retention_ms`（默认 **3000ms**）。窗口内入场结束后三张可静止全亮显示；到期时两张旧卡一起进入 `ttl_fading`，1.8 秒淡出后只留最新 1 条并永久保留。若已有3张时第4张到达，才用 240ms `pushed` 快退挤出最旧一张，其余3张仍按新窗口保留。`snapshot_diagnostics.capacity=3`、`concise_retention_ms=3000`。简洁消息的 `age_ms` 不显示也不随时间改变，`LayeredOverlay` 只在 `PanelView` 真正变化时 render/blit，保留静止与空闲时不重复转换提交未变化整帧，但每0.5秒仍会无重绘重新确认置顶；有实质消息时忽略通用运行时心跳，无实质消息时才用它兜底，陈旧语音仍不显示；Debug 保留诊断明细；无数据不画占位。Agent 模式下 `*` 是**独立的完整总览滚动队列**（自带三格/动效/游标），不是各频道拼接；每个 Agent 本地频道从全部可见事件按身份先分流，再有各自独立的三格队列、12 秒满队 TTL、1.8 秒慢淡出、240ms 快退、入场动画与看门狗游标。普通消息年龄取服务原始 `received_wall_ms`，看门狗按上文 occurrence 规则。无归属语音只进总览/相应模式，不硬塞进 Agent 频道；带合法显式身份的任意适配器事件归其自身频道。隐藏频道仍随真实时间推进，切回不重置、不重播，被挤出/过期项不能从旧快照复活；真正切换模式仍按既有 reset/水合语义并保留各频道活跃看门狗恢复锚点。完整的每频道持久化和 v1→v2 迁移见 [MULTI_AGENT_CHANNELS.md](MULTI_AGENT_CHANNELS.md)。
- Agent 模式下，运行时自动兜底与显式汇报是不同记录：看门狗通用 `agent.activity/runtime`（`data.origin:"runtime_watchdog"`、固定文案、短 TTL state）只作活性兜底，不覆盖真实报告正文，也不清空最近报告历史；有真实报告时它是单独携带的候选。仍处于 `holding` 的卡重复接纳只续命，不重播；已进入 `ttl_fading` 的不被刷新复活；被挤出或彻底过期后，下一次刷新按上述规则作为新 occurrence 重新入场，满三格时按同一规则挤出最旧卡。`data.status:"unreported"`（`agent.result`）是真实可见的诚实终态，不伪装 completed。每个 Agent（根和子代理）都通过自己注入的身份发布、拥有自己的频道与看门狗；旧版“只有主 Agent 报告/子代理被忽略”不再适用。`agent.rationale` 仅 Debug 等诊断查看，正常 Agent 流不展示。
- 启用扩展模式（`--enable-extra-modes`）的本地构建还提供 **`game` 游戏视图**。它只显示全局总览 `*`，按到达顺序合并 `game.*` 与所有 Agent 的公开进度、计划和结果（`agent.activity`、`agent.plan`、`agent.result`）。
  - 隐藏 `data.origin="runtime_watchdog"` 的普通心跳，空队列也不用心跳兜底。结束心跳（`agent.result` 或 `data.status` 为 `blocked`、`failed`、`error`、`partial`、`completed`、`done`、`unreported`）与显式汇报一样参与排序。
  - 筛选后最多取最新 5 条，最新 3 张卡片不设期限。其余卡片各自倒计时 12 秒，再用 1.8 秒淡出。满 5 张时再来一条，最旧一张在 240 毫秒内退出。

## 客户端、CLI 与回显校验

- Python `publish_once(...)`、`heartbeat_once(...)`、`PanelPublisher.publish(...)` 新增可选关键字 `agent_id`、`agent_name`、`parent_agent_id`。只把非 `None` 的字段放进线路 payload，省略或 `None` 不发送；旧调用完全兼容。`heartbeat_once` 与 `publish_once` 同由 `agent_live_panel.client` 导出。
- **显式身份必须被回显**：请求带 `agent_id` 时，`publish_once` 核对响应的 `event`，`PanelPublisher` 后台发送也核对 `result.event`，`heartbeat_once` 核对心跳响应体。`agent_id` 必须完全一致；显式提供的规范化 `agent_name` 必须一致；显式提供的非 `null` `parent_agent_id` 必须一致。缺失/不同即抛 `PanelUnavailable`（异步发布计入 `errors`，不计 `sent`），即使旧服务返回 2xx 也不算支持身份。没有显式 `agent_id` 的旧式请求不做身份回显检查，可继续对旧服务工作。
- CLI `scripts/agent_panel.py`：`publish` 与 `heartbeat` 支持 `--agent-id`、`--agent-name`、`--parent-agent-id`；`snapshot` 与 `events` 支持 `--agent-id` 过滤。发布/心跳复用上述客户端回显校验；`snapshot --agent-id` 与 `events --agent-id` 还核对响应顶层 `agent_id` 等于请求值，缺失或不匹配按不支持报错（非零退出），不会把旧服务的未过滤全局结果冒充过滤成功。CLI 不会从本机环境自动猜身份，扩展适配器需自己提供；DSH 内的 Agent 身份则由插件运行时自动注入，模型不能通过工具参数选择。
- DSH 看门狗对显式汇报、自动脉冲、未汇报结果和每 Agent 心跳逐次执行等价的身份回显校验；未确认的结果不能计为已汇报或终态确认，也不阻止真实任务继续。

## 幂等、顺序、生命周期

- SQLite `seq` 由服务单写者分配，客户端并发写入以服务顺序为准；state 的 `received_wall_ms` 用于焦点新鲜度，优先级用于高优先公开提醒。
- 发布时先做近期内容去重：同身份、同来源/主题/槽位且内容相同、未过期的近期事件会直接返回原事件（`deduplicated:true`），即使本次 `event_id` 不同也不会新建记录。只有未命中去重时才执行插入；此时若 `event_id` 与已有事件重复会返回 422。调用方应为每次新的逻辑尝试生成新的 `event_id`，重试时保留原 ID 并依赖内容去重处理。
- 服务独立于任何生产者；生产者退出不会删除其最后 state 或持久身份目录，来源/身份在线字段会过期。需要自动消失的瞬时信息请设置 TTL 并发送撤销/新 state。
- `GET /api/v1/stream` 和发布 API 的 v1 字段只做向后兼容增量；破坏性变化必须使用新 protocol 版本名。`@legacy` 是新服务保留给旧数据的兼容入口，不是新的可写身份。
