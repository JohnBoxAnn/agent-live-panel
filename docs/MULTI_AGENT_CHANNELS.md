# 多 Agent 身份、父子关系与频道切换（当前服务 0.1.1）

> **状态：已实现。** 当前服务版本 `0.1.1`，DSH 插件版本 `0.1.1`；协议名仍是 `agent_panel.v1`，身份字段均为向后兼容的 additive 扩展。线路细节以 [AGENT_PANEL_PROTOCOL.md](AGENT_PANEL_PROTOCOL.md) 为准。当前测试清单共 **203 项**（Python 142：29+31+10+7+30+35；Node 61=看门狗 42+自动启动 10+会话跟随桥 9）。
>
> **信任边界：** 这是本机可信写者之间的逻辑隔离，不是凭证级安全。所有人共用本机 bearer token，持有者可声明任意合法身份、读取全局数据；服务校验格式、回显及父子一致性，但不提供多租户授权。

## 1. 身份是正交维度

- `source` 是生产者/适配器，例如 `dsh.agent`、`voice.stt`；`channel` 是主题，例如 `agent.activity`、`agent.result`。两者都不等于 Agent 实例。
- `agent_id` 是稳定、公开、不透明的 Agent 实例键，DSH 使用 `Agent.id`（SessionId），显示名绝不作为键。格式为 `^[A-Za-z0-9][A-Za-z0-9_.:@+/=-]{0,127}$`。缺失或 `null` 归为内部保留值 `@legacy`（旧数据/旧客户端）；显式 `@legacy`、空串、非法字符、纯空白和非字符串拒绝（422）。`@legacy` 可作为只读过滤值，不能作为显式发布身份。
- `agent_name` 仅展示、可选；去首尾空白并压缩空白，规范化后 ≤120 字符，空值归一为 `null`。允许后续改名，不参与内容哈希、队列键或身份路由。注册表当前展示名覆盖旧事件的发布时名称。v1.15 新增只由 DSH 会话上下文写入的 `title/fallback_title` 列；渲染器显示名称的优先级为 `title → fallback_title → name → Agent <短id>`，它们都不参与身份路由。
- `parent_agent_id` 是直接父 Agent 的合法非 legacy `agent_id`；只能搭配显式合法 `agent_id`，不能是自身或 `@legacy`。省略/`null` 表示本次未声明父级，对已绑定子级则等同请求清空并冲突。允许前向引用；`root_agent_id`、`depth`、`children` 只由服务派生，客户端携带即 422。
- 服务把**所有**缺失身份的旧事件/请求存入 `@legacy` 存储桶，但渲染器的 Agent 本地频道只把未带身份的 `source:"dsh.agent"` 旧事件归入可见的 `@legacy` 频道；无身份语音、游戏、模式和系统事件不归到任何真实 Agent 频道。带合法显式 `agent_id` 的其他适配器事件则进入该身份自己的频道。

## 2. 服务端隔离与父子关系（已实现）

- **去重**：非 legacy 内容哈希包含规范化 `agent_id`，`@legacy` 保留身份引入前的旧摘要以兼容旧库；`agent_name` 与 `parent_agent_id` 不参与哈希。查询同时 `WHERE agent_id=? AND content_hash=?`。不同 Agent 相同文字得到不同哈希和不同 seq；同一 Agent 相同内容仍去重并保留原 `seq/received_wall_ms`，只刷新 `last_seen_wall_ms`/TTL/`duplicate_count`，可改名但不改哈希。
- **状态**：最新 state 的键是四元组 `(agent_id, source, channel, slot)`，不同 Agent 同名主题/槽位不互相覆盖，TTL 独立过期。`/health.active_states` 也按四元组计数。
- **在线心跳**：presence 键是 `(agent_id, source)`。一个身份 idle 只清除该身份的该来源，A idle 或过期不清除 B，同 Agent 另一来源也不受影响。`sources` 保留旧按来源聚合形状（同来源任一身份仍新鲜 running 就仍在线）；`agents[]` 汇总各身份自己的 `online/presence/last_wall_ms`。`@legacy` 心跳仅参与旧来源聚合，不注册真实 Agent。
- **注册表**：SQLite 持久保存非 legacy 的 `agent_id/name/title/fallback_title/parent_agent_id/first_wall_ms/last_wall_ms`。首次合法非空父级完成绑定；此前只以根出现的身份也允许后来完成首次绑定。重复相同父级幂等；**绑定后后续每一次事件发布和心跳都必须带同一父级**，换父、清空或省略/`null` 父级均返回 **409** 和 `code:"agent_parent_conflict"`。v1.15 的 `session-context` 同样不能改绑/成环（409，整个标题同步事务回滚）；它省略父级时保留既有绑定、不视为清空。自指为 422；间接环、前向引用后反向认领形成的环返回 409。前向引用（父尚未出现）合法。拒绝是原子的：不写事件、不占 `seq`、不改名字/父级、不刷新去重，也不改变心跳 presence。关系不随 TTL、快照淘汰、历史环形修剪或重启消失，改名保持父级与树位置。
- **校验**：新增字段由协议显式校验并保留；未知顶层字段被丢弃，派生字段即使是 `null`/空数组也拒绝。`event_id` 兼容策略不变。
- **快照**：每条 state/recent/event 均带 `agent_id/agent_name/parent_agent_id` 与摘要/去重字段；`agents` 是持久目录列表，条目另带 `title/fallback_title`；新增 `agent_recent` 分身份桶与 `current_session`（`agent_id/revision/observed_wall_ms/name/title/fallback_title`，过滤快照仅在过滤项就是当前项时返回）。`snapshot.seq` 是包含过期行的事件表最大 seq，全表高水位且不受过滤影响，用于新 SSE 游标；`events.last_seq` 仍是最后返回或请求的游标。带 `?agent_id=` 的 snapshot/events/stream 在 SQL 或建视图时先过滤后 limit/截断；snapshot/events 及 SSE 初始快照在显式过滤时顶层回显 `agent_id`，update 帧是自带身份的原始事件。`/health.features` 为 `agent_identity/agent_registry/identity_echo/agent_filters:["snapshot","events","stream"]/dsh_session_follow`，不含身份目录。
- **客户端与 CLI**：`publish_once`、`PanelPublisher.publish`、`heartbeat_once` 支持可选 `agent_id/agent_name/parent_agent_id`；CLI `publish/heartbeat` 对应 `--agent-id/--agent-name/--parent-agent-id`，`snapshot/events` 支持 `--agent-id`。客户端对显式身份校验响应回显：id 必须相等，显式提供的规范化 name 与非空 parent 必须匹配；旧服务吞字段时按失败，不把 2xx 当成功。CLI 过滤还校验响应顶层 `agent_id` 回显。旧无身份调用不做回显检查，继续兼容。

## 3. DSH 插件与看门狗（已实现）

- **身份注入**：`agent_id = Agent.id`；`agent_name = subagents.namesOf(agent).self`（可选服务，清洗、≤120；失败/缺省回退 `Agent <短id>`），只展示，不读会话标题、提示或用户文本。仅当真实 session header 的 `origin === 'subagent'` 时取 `parent_agent_id = header.parentSession`（合法、非空、非自身）；普通顶层、side/rewind/普通 fork 即使有裸 `parentSession` 也不冒充子级，无法判断时省略声明。身份记忆会保留已观察到的真实父级/展示名，临时缺服务不擦除，后续真实改名仍生效。无效/缺失 `Agent.id` 的旧形态不带身份字段，由服务归 `@legacy`。
- **所有 Agent 自动带身份**：根与子代理都是合法 Agent 时，它们的事件、自动脉冲、未汇报终态与心跳都自动携带 `identityPayload(identity)`。显式 `agent_panel_publish` 不再抑制子代理：移除了 `isPrimaryAgent` 发布门控（该函数仅为兼容导出保留），子代理可正常汇报并进入自己的频道；不再返回 `suppressed:true`，看门狗也不忽略子代理。
- **模型不能选身份**：工具 schema 只暴露 `status/channel/title/text/kind/priority`（`additionalProperties:false`），身份只取实时 `exec.agent` 经 `watchdog.identityFor` 合并的实际绑定；即使模型参数夹带 `agent_id/agent_name/parent_agent_id` 也不会读取或作为身份。工具里的 `channel` 只是报告主题，不是渲染器频道选择。切换渲染频道是用户本地 UI 操作，没有额外工具参数/API。
- **每 Agent 独立看门狗**：`AgentProgressWatchdog` 不是单例 Actor。它按 Agent id 维护独立的 actor/当前 Turn/agentRef、启动与幂等、显式汇报绑定、工具计数、心跳 single-flight、静默兜底、终态/未汇报、disposed 与回收状态。一个 Agent 的 idle/终态/失败/过期心跳不会结束或清除另一个；同 ID 新一轮 running 与旧轮 settling 互不删除；迟到 ack 只按捕获的 turn token / accepted seq / agent ref 条件生效，旧 ref 的迟到 idle/disposed 被忽略。
- **真实轮次与心跳**：插件监听 `agent/status`、`tools/result`、`agent/disposed`、`session/event`。只读 `session/event` 中 `turn/start|turn/end` 的 `session.id` 与 `data.turn`，不读消息/工具载荷；首个 `turn/start` 认领由状态创建的临时轮次，`turn/end` 只结算匹配轮次，下一轮到来时若旧轮漏了 end，先把旧轮入队结算，再开启全新轮次。`agent/status` 的 running 驱动每约 1.5 秒心跳并在真实轮次之间继续保活；idle/disposed 停止并尽力发 idle。重复 running/idle 幂等。`tools/result` 只记非面板工具名/错误布尔；有 `exec.agent` 归该 actor，没有时仅在恰好一个活动轮次时可归属，多活动则忽略。
- **统一 per-Agent FIFO**：显式汇报、自动 pulse、自动 `unreported` 终态共用同一 Agent 的串行队列；同一 Agent 的汇报/兜底不并发抢序，不同 Agent 的队列独立并行。显式调用只在该次排队的 HTTP 与回显校验完成后返回自己的结果，不在队列任务内部等待自身。任何失败只记诊断，不抛回真实任务。
- **回显与诚实兜底**：看门狗对发布事件和心跳响应校验 agent id（以及声明的规范化名称、非空父级）；缺失/不匹配视为失败，不更新已汇报/终态，不触发完成计数；旧服务未回显的“completed”失败后，实质任务仍可产生诚实的 `unreported`。固定兜底文案 `正在处理当前任务。`、8 秒静默节奏、15 秒 TTL、显式汇报延后自动脉冲、终态后不再脉冲、重复 ack 仅接受本回合 accepted seq、显式去重不重置 cadence、`unref` / dispose 后静默、隐私边界与净化日志均保留；所有身份字段不含时间或随机 token，真实 turn token 不下发到公开事件。

## 4. 展示模型与本地频道切换（已实现）

本节的三格队列规则适用于 `agent` 模式。启用扩展模式的本地构建中，`game` 只用总览 `*` 汇总 `game.*` 和所有 Agent 的公开进度、计划与结果，最多显示 5 张，稳定后保留最新 3 张。运行时心跳只显示结束通知，详见[呈现模式与信息流](AGENT_PANEL_PROTOCOL.md#呈现模式租约与本地-agent-频道)。

- **Agent 本地频道**：`agent_id/agent_name` 进入 `PanelMessage`，渲染频道目录由快照 `agents` 与全部可见活跃事件共同生成，不从当前三条结果反推。原始目录按稳定顺序保存；**菜单显示顺序**则把根/兄弟按 `online:true` 优先、`last_wall_ms` 降序（`@legacy` 最后）排，确保当前活跃会话出现在第一页，且在线项带绿点。`*` 是保留的只读汇总视图，菜单显示 **“全部（总览）”**，不是发布频道；Agent 始终只发布到自身 `agent_id` 频道。只有一个实际频道（单个 Agent 或纯旧数据）时保持原两按钮、几何、无身份标签和等价行为；多个实际频道时卡片元信息显示轻量 Agent 名称，长名省略且不挤压年龄/正文，消息/看门狗缓存键包含身份。
- **第三按钮与菜单**：仅 Agent 模式且 `agent_channels > 1` 时出现频道按钮，位于收起、模式按钮下；其他模式隐藏并忽略频道点击。频道菜单首行是 `全部（总览）`，其后按活跃/最近顺序列根会话并显示在线状态点；**子代理默认逐级折叠不占页位**。父行右侧 `tree_toggle:<id>` 小命中区（24px）显示 `+`/`−`，点击只展开/收起该层直接子级，不改变当前选择、不关闭菜单；子级自己的 `+` 再展开下一层。选中子代理打开菜单时会自动展开祖先路径。重名（含真实名称叫“全部”）追加短稳定 ID 消歧；每页 5 项只计可见节点，全部命中与绘制都在 `160×264` 控制画布内，重开定位到已选项所在页。模式菜单与频道菜单互斥。频道选择只改本地 `selected_agent_id` 并写 `renderer_ui.json`，不调用模式 API、不创建/释放租约；模式与频道正交。
- **自动跟随当前 DSH Session**：v1.15 的 DSH Web Client 从 `ctx.sessions.list` 读取 `retainedBy.mainView>0` 的会话及 `title`，通过 Host 鉴权路由同步到面板服务。服务持久化 `current_session` 与单调整数 `revision`（仅当前 Agent.id 改变时递增），渲染器把已处理的 `(agent_id,revision)` 记为 `renderer_ui.json.dsh_current_agent_id/dsh_current_revision`。首次拿到 DSH 当前会话（包括从旧版升级、旧手动 pin 没有 DSH 水位）时选中它并清除显式 flag。之后在同一 revision 内，用户点击频道（含总览）仍固定为 `agent_channel_explicit:true`，其他 Agent 活动、标题更新或面板重启都不抢走；**只有 DSH 真正切换到新 Session（revision 变化，含 ready 空列表的显式清空）时**，面板自动选中新会话并清 explicit，重新进入跟随。Client 仅在 `phase==='ready'` 时发送 `view_ready:true`；空 `pending` 初始化列表不发送，ready 且无主视图会话时服务清空旧 current 并递增 revision；不带 `view_ready` 的旧式 null 仍是 no-op。新会话即使从未来过面板，也会由服务以真实标题创建占位频道。被固定频道消失仍按旧规则回落总览。未获得 DSH 上下文（旧服务/无 DSH 客户端）时仍使用旧回退：未手动选择时选活跃/最近根 Agent，排除子代理并优先 `online:true`、`last_wall_ms`；旧隐式 `"*"` 自动迁移。总览与各频道各自仍保持独立的三格队列，不影响历史存储。
- **每个频道独立队列**：`*` 与每个 Agent 频道各有常驻的 `FeedMotion` 通道（`ChannelMotion`）。候选先按身份过滤再取容量，每频道独立三格队列、满三才启动的 12 秒 TTL、1.8 秒慢淡出、240ms 快退、入场幽灵与看门狗游标；一个 Agent 的新报告只挤掉它自己频道的最旧卡，不影响另一 Agent 的卡或游标。`*` 是按原规则处理全部活跃事件的**独立完整滚动队列**（有自己的三格、动画和游标），不是动态拼接各 Agent 视图，也不是全局先截断后分频道。具体 Agent 频道只收该身份事件，无归属语音不硬塞；`*` 的 Agent 语义仍可按原规则包含新鲜语音。总览和频道中普通消息年龄均取原始 `received_wall_ms`。
- **隐藏仍推进、切回不重播**：在 Agent 模式内，所有频道通道在每个快照轮询与渲染帧都推进；本地选择只决定 `PanelUiModel.view()` 展示哪条已经推进的帧。隐藏频道的入场、TTL、慢淡出/快退照常按真实时间走，切回不 reset、不重建、不重播。被挤出或彻底过期项不会因旧快照重现；正在 TTL 淡出的看门狗不被新刷新复活，结束后下一次刷新才按新 occurrence 入场。真正切换模式仍沿用 reset/水合语义：通道重填自实时快照，活跃看门狗的出现锚点保留，不重置年龄或重播。
- **看门狗 per-channel 游标**：同一 owner 的看门狗还在屏上时原地续命，不重置年龄/入场/TTL；被挤出或彻底过期才忘记该频道恢复游标。不同频道可同时持有各自 occurrence。改名/父级元数据变化只刷新在屏卡片文字，不当作新到达、不改变时间线。
- **持久化与迁移**：`renderer_ui.json.agent_channel` 保存本地选择，v1.14.2 起另存 `agent_channel_explicit`，v1.14.3 起另存 `agent_tree_expanded`（展开的父 Agent id 列表，默认空 = 逐级折叠），v1.15.0 起另存 `dsh_current_agent_id/dsh_current_revision`（已处理的 DSH 选择水位；缺失=尚未处理，`reset()` 清回 `null/-1` 以重新跟随）。改名按稳定 id 保持；被固定频道消失或值非法时回落并持久化 `*`，同时清除显式标志回到自动模式；旧文件没有标志位时，具体频道 id 仍视为显式选择，只有旧的隐式 `agent_channel:"*"`（或缺失/损坏）按自动模式处理：加载后选中当前活跃根 Agent 或 DSH 当前会话并写回新 id 与 `agent_channel_explicit:false`；`@legacy` 仍可显式保存。UI 写入采用互斥/原子 JSON，失败保留 dirty 以便重试。`renderer_motion.json` 由 `ChannelMotion` 写为 v2：`{"version":2,"watchdog_resume":<概览游标或null>,"channels":{"*":{"seq":…,"received_wall_ms":…,"age_anchor_ms":…}, "<agent id>":{…}},"watchdog_retired":{"*":{"seq":…,"received_wall_ms":…,"last_seen_wall_ms":…}, "<agent id>":{…}}}`。`channels` 保存活跃出现的看门狗恢复锚点；`watchdog_retired` 保存已淡出/被挤出的 occurrence 最后观察到的 accepted `last_seen` 水位，模式重建或重启后同一旧快照行不能复活，严格更新的刷新仍可重新入场；普通消息靠服务原始时间不依赖本地游标。加载时逐频道校验并隔离损坏条目：非映射、非法 id/字段/类型、非正必要值不恢复该条；v1 只有顶层 `watchdog_resume` 时同时迁移到 `*` 与 `@legacy` 通道，v2 若缺 `*` 键则用顶层概览游标兜底。大流量下 `_seen_real` 有界裁剪必须保留所有仍在 `entries` 中的活跃 key，防止同一已显示消息被再次入队。

## 5. 实际落地补充与差异（相对早期契约）

1. **`agent_recent` 已落地**：快照除全局 `recent`（最近 24 条非 state，可能被单一身份挤满）外，新增按身份分桶的 `agent_recent`，每桶最多 `snapshot_recent` 条（默认 24）、独立限额。服务扫描完整保留日志（上限为 `max_history`）建立桶，渲染器合并 `states/recent/agent_recent` 并按 `event_id`/`seq` 去重，所以某个繁忙 Agent 的突发不会让另一个 Agent 从快照水合时丢失自己的三条报告。`recent` 旧形状与全局视图保持兼容。
2. **总览是独立常驻通道**：`*` 在 `ChannelMotion` 中有自己的 `FeedMotion` 实体，拥有独立三格、TTL、幽灵、看门狗恢复游标；它不是按需把各频道前三条再拼起来，单 Agent/旧数据下才与原视图等价。`stream` 的显式身份过滤会贯穿初始快照后的每个增量页，初始游标取全表高水位，不会为过滤连接回放过期历史。
3. **目录形状补充**：`snapshot.agents` 是列表，每项同时给 `id` 与 `agent_id`、`name`（非 `agent_name`）、`title/fallback_title`、`parent_agent_id/root_agent_id/depth/children/online/presence/first_wall_ms/last_wall_ms`；`snapshot.current_session` 为 `{agent_id,revision,observed_wall_ms,name,title,fallback_title}|null`。只注册非 legacy 身份；过滤快照只保留所选目录项和匹配的 current，但 root/depth/children 先按全量关系计算后再裁切。前向引用尚无目录项的父在渲染目录中可出现为稳定占位根，子级缩进其下；未知的当前 DSH 会话则作为当前占位频道注册，不批量注册未使用面板的历史会话。
4. **DSH 轮次更精确**：真实 `session/event` 的 `turn/start|turn/end` 是绑定轮次的主要观察，分别认领和结算对应轮次；`agent/status` 仍驱动 running 心跳和兜底，running 阶段在真实轮次之间继续保活，idle/disposed 才结束该运行阶段并处理未闭环轮次。迟到 ack 的接受集合按本回合实际接纳的 seq 判定，不以墙钟猜旧轮。
5. **持久化版本明确**：多频道看门狗游标文件是 v2，旧 v1 单游标迁移到 `*` 与 `@legacy`；本地选择键为 `agent_channel`，v1.14.2 新增 `agent_channel_explicit`，v1.14.3 新增 `agent_tree_expanded`（旧文件缺省即空集/逐级折叠），v1.15.0 新增 `dsh_current_agent_id/dsh_current_revision`（旧文件缺省即无水位）。SQLite 旧库启动时自动为 `agents` 增加 `title/fallback_title` 并创建单行 `dsh_context`；旧数据库无损，`agents` 既有 name/关系不变。文件名/键名与旧安装兼容，不把旧单值游标误当多频道通用状态。

## 6. 当前验证范围

- 服务后端 30 项（`scripts/test_multi_agent_backend.py`）：前述身份/后端回归，加 v1.15 的当前会话与标题同步、revision 只在切换时递增、持久/过滤隔离/未知当前占位、HTTP 鉴权/校验/父子冲突原子回滚，以及停止命令对“已停止”和鉴权失败的区分。
- 渲染/交互合计 76 项（`scripts/test_panel_motion.py` 31、`scripts/test_multi_agent_render.py` 35、`scripts/test_overlay_dirty_region.py` 10），覆盖前述目录/频道/动画回归、真实标题优先与人类回退、DSH 切换自动跟随、旧手动 pin 升级接管、同一 revision 内手动固定与标题变化不被抢、跨重启水位、子代理当前会话自动展开、简洁保留窗口/三卡到期/第四张挤出/心跳兜底、游戏模式的心跳筛选与五张退至三张、视觉键与局部 DIB 更新。
- 插件加载自动启动 10 项（`scripts/test_agent_panel_autostart.mjs`）与 Host/Web Client 会话跟随桥 9 项（`scripts/test_agent_panel_session_follow.mjs`）：loopback/EXE 定位、单次 detached start、健康等待/超时、缺 exe 与 spawn 错误降级、非 loopback 跳过、工具不阻塞；Host 归一化/边界、真实浏览器 payload 构造、无主视图选择时仍同步其他会话与标题、去重/重试/切换/ready 与 pending 空列表区分/销毁、受认证路由的转发与拒绝路径、webServer 延迟就绪后再注册路由，以及大量中文会话标题的请求字节预算。
- `test_agent_panel.py` 29、`test_panel_motion.py` 31、`test_overlay_dirty_region.py` 10、`test_panel_watchdog_replay.py` 7、Node `test_agent_panel_watchdog.mjs` 42，加多 Agent 后端 30、多 Agent 渲染 35、自动启动 10、会话跟随桥 9，共 **203 项**。
