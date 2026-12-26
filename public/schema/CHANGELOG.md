# 契约变更日志 (CHANGELOG)

> 遵循 AC 范式 v6 rules-3 §六 契约版本化规则。所有契约变更必须记录版本号、变更内容、变更原因、影响范围。

## [1.22.0] - 2026-12-26

### 变更内容

- **数据契约扩展（MINOR，纯新增可选字段）**：`schema/firewall_decision.schema.json` `@version 1.0.0 → 1.1.0`——`definitions/firewallStatsPayload.properties.stats.properties` 新增 `llm_degraded: boolean`（不进 `required`，仅新增）：值为「近 60s 内是否发生过模型复核超时」，实现口径见 `server/services/firewall.py::get_stats()` + `_llm_degraded()`（时间戳环形 `_llm_timeout_ts`，窗口 `_LLM_DEGRADED_WINDOW_SEC = 60`）。
- **配置契约补齐（MINOR）**：3 份空壳配置契约由 `UnifiedConfig.model_json_schema()` 机器生成，`properties` 由 **0** 补为完整字段表（`_seedStage: true → false`，新增 `_generatedFrom` / `_generatedAt` / `@version 2.0.0` 溯源）：
  - `config_template/unified_config.schema.json` → **2.0.0**：35 个顶层节 + 81 个 `$defs`（完整 `UnifiedConfig`，含新增的 `services.vad` 运行期写回位）。
  - `config_template/settings_json.schema.json` → **2.0.0**：`config/settings.json` 子集（`services` + `tts` 两节，`$ref` 指向同一批 `$defs`）。
  - `config_template/default_yaml.schema.json` → **2.0.0**：顶层节视图（与 `unified_config` 同源，`_note` 说明原 `config/default.yaml`/`validation.py` 已并入 `UnifiedConfig`）。
- **配置契约说明补充（PATCH）**：`config_template/env.schema.json` → **1.0.2**：`properties` 仍为空并**如实保留 `_seedStage: true`**，新增 `_seedStageReason` 说明「env 由 `.env.example` 承载，不是 `UnifiedConfig` 的字段子集」，`_todo` 首条同步该口径（不伪造 properties）。
- **配置契约新增字段（MINOR，运行期写回）**：`unified_config.schema.json#/$defs/ServicesConfig` 新增 `vad`（`$ref: VadConfig`，含 `parallel` 子节，字段：`enabled`/`mode`/`silence_threshold_ms`/`energy_threshold`/`subframe_ms`/`webrtc_vote_ratio`/`consistency_window_ms`/`max_utterance_ms`，默认值与 `_get_default_vad_config()` 逐键一致）。对应实现 `server/config.py::VadConfig` / `VadParallelConfig`，由 `PUT /api/config` live 节写回。
- **接口契约新增（MINOR）**：新增 `interface_stub/graph.pyi` `@version 1.0.0`——29 条图端点（`/api/graph` 前缀：节点 7 / 边 5 / 遍历与路径 3 / 语义 3 / 观测 4 / 算法 4 / 导出 3）+ 15 个 DTO；异常契约按 403（导出端点鉴权）/400（导出路径越界、建边非法）/404（节点、边、路径不存在）/422（Query 越界）/500 分级声明，并登记 `agent_id` per-agent 隔离与 `weaviate.api_key` 脱敏口径。
- **接口契约扩展（MINOR，纯新增）**：`interface_stub/firewall.pyi` `@version 1.0.0 → 1.1.0`——①`FirewallV3Config` 新增 `effective: Dict[str, Any]`（`GET /api/firewall/v3/config` 运行期真值段，旧回显键保留）；②`FirewallStats` 新增 `llm_degraded: bool`。

### 变更原因

- 验证报告 `.trae/specs/harden-danmaku-firewall-honeybadger/verification_report.md` 的 5 项后端未通过项（B5 / C3c / D4 / F6 / H1）修复：F6 的「审核降级」态此前**后端无键**（`get_stats()` 只有 `llm_timeout`），前端 `DanmakuPage` 读 `llm_degraded`/`degraded` 永不触发；H1 的四份配置契约 `properties` 为 0（空壳）、`graph.pyi` 缺失、`/api/firewall/v3/config` 无 `effective`、`services.vad.parallel` 未写回。
- 人类已在本轮修复任务中显式授权写 `public/`（子任务指令原文列明 H1 四类改动，含「每项都要在 `public/CHANGELOG.md` 或 `public/schema/CHANGELOG.md` 追加条目」）。

### 影响范围

- **MINOR（纯新增）**：新增 `graph.pyi`、`ServicesConfig.vad`、`FirewallV3Config.effective`、`FirewallStats.llm_degraded`、`stats.llm_degraded`；无字段删除、无类型变更、无必填性反转。
- **行为口径变化（消费方须知）**：`GET /api/firewall/stats` 顶层新增 `degraded`（与 `stats.llm_degraded` 同值）——前端可用任一读法；`GET /api/firewall/v3/config` 的 `effective` 才是运行期真值，原四段回显仍保留（未经钳制，不得作为生效值使用）。
- **契约生成方式变更**：`unified_config` / `settings_json` / `default_yaml` 三份 schema 自此为**机器生成产物**，后续字段变更必须先改 `server/config.py` 再重新生成，禁止手改 properties（避免契约与实现再次漂移）。
- 版本序列：`1.21.0` → `1.22.0`（MINOR）。

## [1.21.0] - 2026-12-26

### 变更内容

- **数据契约新增（MINOR）**：新增 `schema/firewall_decision.schema.json`（@version 1.0.0，draft-07，`$id: https://cxo.local/schema/firewall_decision.schema.json`，11 个 definitions）
  - `moderationDecision`：约束 `server/services/firewall_v3.py::ModerationDecision` 五字段——`level` 枚举 `allow|suspect|malicious|unknown`、`reason`（非闭集，附实现枚举示例）、`score` 整数 0-100（`_clamp_score` 钳制）、`injected` bool、`source` 枚举 `rule|llm|canary|degraded`。`required` 全五键，`additionalProperties: false`。
  - 四类 `/ws/live` 广播帧（`{type, data}` 信封 + `oneOf` 判别）：`danmakuFrame`（`danmakuPayload` 必填 `msg_id` 为 16 位十六进制、`risk` 0-100）、`danmakuRemovedFrame`（`msg_id` + `reason`）、`danmakuBiteFrame`（`text` ≤30 字 + `target_user` + `ts` 毫秒）、`firewallStatsFrame`（`stats` 全 14 键，与 `FirewallService.get_stats()` 逐键一致，`blocked_by_reason`/`blocked_by_source` 为动态键字典）。
- **数据契约新增（MINOR）**：新增 `schema/firewall_limits.schema.json`（@version 1.0.0）——补齐对账表 D-9 / D-10 的「代码有字段但契约缺失」：
  - `definitions.limitsFirewall`：`limits.firewall` 5 键（`max_message_length` 10000 / `max_messages_per_second` 5.0 / `max_messages_per_minute` 100 / `duplicate_threshold` 3 / `duplicate_window_seconds` 30），默认值与 `server/config.py::FirewallLimitsConfig` 逐键一致。此节是防火墙限频的**唯一真实消费点**（`firewall.py::FirewallService.__init__`），此前 `public/` 零命中。
  - `definitions.meetingDanmakuSource`：`meeting.danmaku_source` 5 键（`type` 枚举 `none|bilibili|rdf` 默认 `none`；`host`/`port`/`room_id`/`websocket_url`），默认值与 `server/config.py::DanmakuSourceConfig` 逐键一致。
- **配置契约新增（MINOR）**：新增 `config_template/firewall_v3.schema.json`（@version 1.0.0）——`services.firewall_v3` 四段（`interrupt` / `bite` / `canary` / `suspect`），默认值与钳制区间**逐键取自** `server/services/firewall_v3.py::_default_config()` 与 `normalize_v3_config()`（`timeout_ms` 200-30000、`polling_interval_ms` 100-60000、`concurrency` 1-32、`batch_window_ms` 0-5000、`score_per_hit` 1-100、`threshold` 1-100、`window_sec` 30-3600、`escalate_block_sec` 0-86400）；机器比对结果 `mismatches=[]`（默认值与运行期归一化输出零差异）。
- **接口契约新增（MINOR）**：新增 `interface_stub/firewall.pyi`（@version 1.0.0）——7 条端点（`GET /api/firewall/config`、`GET /api/firewall/v3/config`、`GET /api/firewall/stats`、`GET|POST /api/firewall/blocklist`、`DELETE /api/firewall/blocklist/{user_id}`、`GET /api/firewall/rejected`）+ 16 个 DTO（含 `FirewallEffectiveConfig` / `FirewallStats` / `BlocklistItem` / `AddBlockRequest` / `DispositionItem`），异常契约按 404（`not_found`）/422（`user_id` 空串）/500 分级声明。

### 变更原因

- spec `harden-danmaku-firewall-honeybadger` 对账（`.trae/specs/harden-danmaku-firewall-honeybadger/contract_gap_audit.md`）表 B-1/B-2/B-7 与表 D-9/D-10 证明：防火墙配置回显与运营端点**无任何 `.pyi` 载体**（`STUB_INDEX.md` 计划中的 `config.pyi` 从未生成），新帧 `danmaku_removed`/`danmaku_bite`/`firewall_stats` 与 `danmaku` 的 `msg_id`/`risk` **无数据契约载体**，`limits.firewall` 与 `meeting.danmaku_source` 在 `public/` **零命中**——新端点与新手写实现无法被契约校验。
- 人类已显式授权写 `public/`（Task 7A.4 [V] 闸门），本批即 s0601 契约变更流程入口。

### 影响范围

- **MINOR（纯新增）**：3 份新文件 + 1 份新存根，无既有契约文件被删除/改字段/改类型/反转必填性，下游不受阻断。
- **口径声明（非契约破坏，消费方须知）**：`GET /api/firewall/config` 响应体的 `llm` / `blocking` / `decision` / `enabled` / `rules` 均标记为 **legacy 回显**（运行期无消费者，`rules` 为网络 ACL 语义误落），真值以响应体新增的 `config.effective` 为准。该口径同步写入 `interface_stub/firewall.pyi` 模块 docstring 与变更文档。
- **未纳入本批**：`config/settings.json#services.danmaku` / `services.firewall`（不含 `network_acl`）死键的**删除**（本轮只在实际消费点暴露真值、不动运行时文件）；`GET /api/firewall/v3/config` 仍为深合并回显（未加 `effective` 段，权威值为 `FirewallV3Service.get_config()`）；`schema/unified_config.schema.json` 与 `settings_json.schema.json` 仍为空壳（`properties=0`，待 s0201）。
- 版本序列：`1.20.0` → `1.21.0`（MINOR）。

## [1.20.0] - 2026-12-13

### 变更内容

- **数据契约取值域放宽（MINOR）**：`schema/motivation_v2_ext.schema.json#/definitions/directionChoice/properties/dir_slot` 的 `maximum` 由 **15 → 255**（`minimum: 0` 不变）。槽位上限 256 = CX-S 引擎 `kMaxDirs` = `cx_steer.ids.MAX_DIRS`；`255` 为最大合法槽位编号。
  - 同批同步 `directionChoice.description`（原"dir_slot 上限 16"→"取 0..255"）与 `steerAck.description`（原"方向槽仍受 directionChoice.dir_slot ≤15 与既有 16 槽约束"→"由 directionChoice.dir_slot 约束，取 0..255"），避免契约自描述与 `maximum` 互相矛盾。
  - 两仓（CX-S / CX-O `public/schema/`）与 CX-S spec `contracts/core/` **三处逐字节相同**：`sha256=8b65f1d1b2ea189e160f240d60e2859839eeb9dcb306365967f043c20e2091f8`（`$id` 不本地化）。
  - CX-S 侧同批另改两份**仅 CX-S 持有**的方向契约：`direction_registry.schema.json` 的 `directions[].slot` / `slot_neg`、`direction_job.schema.json` 的 `request.slot` / `slot` / `slot_neg`，同样 15 → 255（CX-O 无该两份文件，不影响本仓）。
- **显式不变项**：`directionSelection.directions.maxItems` 仍为 **16**（单次 intent 最多带多少个方向，非槽位编号）；`steerAck.units.maximum` 仍为 **64**（= `cx_steer.compiler.MAX_UNITS`）；`intent.ttl_s.maximum` / 各 `layers[].minimum` 等其余区间零改动。

### 变更原因

- 171 情绪方向体系（`.trae/specs/expand-emotion-directions-171`）落 106 方向后，`dir_slot` 实测取值 0..105；旧契约 `maximum: 15` 使**真实目录产出的 intent 无法通过自家 public 契约校验**（`cx_serve/affect_decision.py` 原先只能按目录输出真实 `dir_slot` 并留下"现行契约仍写死 `maximum: 15`"的说明）。
- 人类已批准**扩槽 256 与 public 落盘**；变更影响面、兼容性判定与回退路径见 CX-S `.trae/specs/expand-emotion-directions-171/drafts/public_schema_slot_change_s0601.md`（s0601 草案，6 处 `maximum: 15` 清单）。

### 影响范围

- **MINOR（取值域放宽）**：无字段删除、无类型变更（仍 `integer`）、无必填性反转、无区间收紧。所有既有文档（`slot` / `slot_neg` / `dir_slot` ≤ 15）在放宽后**全部仍然合法**，属于向后兼容的纯放宽。
- **运行时 BREAKING（下游适配项，不是 schema 破坏）**：把 schema 当"上界即数组长度"用的消费者必须同步适配，否则运行期越界——按 16 预分配槽数组、UI 方向下拉固定 16 项、A10 按 16 绑定 `dir_slot` 等。这些适配点在 CX-S spec `tasks.md` 的 T5/T7 登记；**不得**以"版本号是 MINOR"推断下游已适配。
- **未放宽的规模口径**：单请求方向数仍 ≤16（`maxItems`）、单次注入 unit 数仍 ≤64（`units.maximum` = `compiler.MAX_UNITS`）；106 方向全注入会超 unit 上限，仍须按请求裁剪——槽位扩容**不得**被读作注入规模扩容。
- 版本序列：`1.19.0` → `1.20.0`（MINOR）。
- **待人类追认**：本条目对应 CX-S `contracts/FREEZE_PACKAGE.md` §7.9 登记的"槽位 15→255 扩展"，该文件 §1 第 2 行为已冻结标的，其 sha 同批刷新，属**待追认项**（不静默并入）。

## [1.19.0] - 2026-12-13

### 变更内容

- **数据契约扩展（MINOR，AC-3 载体）**：`schema/motivation_v2_ext.schema.json` 定义数 20 → **22**，`schema/motivation_v2.schema.json` 的 `event.type` 8 → **10**；两文件在两仓（CX-S / CX-O `public/schema/`）与 CX-S spec `contracts/core/` 三处**逐字节相同**（`$id` 不本地化）。
  - **P1** `appraisalCreatedPayload` 新增四个**可选**字段：`control`（`[0,1]`）/ `target_relevance`（`[-1,1]` ∪ `null`）/ `goal_state`（`promote`/`hinder`/`neutral`/`unknown`）/ `need_relevance`（object-map：键锁 8 项 needs、值 `[0,1]`、1..8 键）。`goal_state` 与 `target_relevance` 的符号一致性由 4 条 `allOf` 强制（promote⇒≥0、hinder⇒≤0、neutral⇒=0、unknown⇒只能 null）。
  - **P2** `appraisalCreatedPayload.source` 枚举 4 → 5，新增 `independent_llm`（独立语义评价 LLM/VLM）。`probabilities_source` 不变（独立评价仍写 `model`）。
  - **P3** 新事件类型 `feedback` + 新定义 `feedbackPayload`：必填 `rating`（`appropriate`/`too_strong`/`uncomfortable`）+ `intent_id` + `intent_version`，可选 `episode_id` / `reason` / `state_version`。**不得**塞进 `action.result`。
  - **P4** 新事件类型 `calibration.affect` + 新定义 `calibrationAffectPayload`：必填 `target`（`valence`/`arousal`）+ `before` + `after` + `confirmed_by_human`（**const true**），可选 `reason` / `cooldown_s` / `state_version`；`arousal` 档位用 `allOf` 拒负值（不夹取），`control`/`certainty` 不开放手动覆盖。
  - `eventPayload` 判别联合 `oneOf` 8 → **10** 分支，`type` 枚举同步 10 值；`motivation_v2.schema.json` 的 `event.allOf` 8 payload 分支 → **10** 分支（1 条 `generation_round` 规则 + 10 条 payload 绑定 = 11 段）。
  - 夹具：`pre_generated_mock/motivation_v2/`（spec `mock/scenarios/ext/`）新增 `payload.appraisal_carriers` / `payload.feedback` / `payload.calibration_affect` 三组，均在 `index.json` 登记 `event_payload_projection: required`。
- **运行时同步（同批，不加新契约版本）**：`CX-O-SERVER/server/autonomy/core/affect/evaluator.py::project_restricted_to_payload` 的 `source` 投影由 `jev` 改为 `independent_llm`（P2 载体落地，`t6` §9.2 的「借用 jev 标签」退场）；`jev_*` 错误码与审计字段保持不变，`_validate_payload` 仍按新契约复核。同一批把 `CX-O-SERVER/server/autonomy/core/affect/models.py` 的闭集随契约同步：`EVENT_TYPES` 增 `feedback` / `calibration.affect`、`PAYLOAD_REQUIRED` 增两类必填集、`_APPRAISAL_SOURCES` 增 `independent_llm`（EventEnvelope 是契约的运行时镜像，漏改即 `MotivationV2Error`）。

### 变更原因

- AC-3（动机/情绪派生与反馈权限）因载体缺失长期 `未闭合`：`control` 只能写死 0.5（`design/t5_reducer.md` §5.2）、`target_relevance` 无落点（`t5` §6.2 / `t6` §12-D7）、独立 LLM 评价被迫借用 `source=jev`（`t6` §9.2 / `t13` §8-U4①）、反馈三档无事件类型（FR-12 / AC-9 #10）、手动情绪调整无 `valence`/`arousal` 载体（`t13` §8-U2）。
- 人类已批准 `s0601 适配契约变更` 的 **P1–P4 全部四项**（ASK-31）；上游提案 `.trae/specs/implement-motivation-affect-engine/proposals/ac3_affect_carriers.md` 与草案 schema 的正反例（34 条，`mismatch=0`）为本批的依据。

### 影响范围

- **MINOR（纯新增）**：无字段删除、无类型变更、无必填性反转、无区间收紧。旧事件流与旧夹具继续合法（`payload.appraisal_created.json` 原样通过；`source=jev` 仍在枚举内）。
- **未纳入本批**：`episode.target_relevance`（提案 G1，属 MAJOR）；`feedback` 的状态作用面（提案 A5，仅载体）；**冷却拒绝错误码（A6 未裁决，本批不新增任何错误码，`motivation_v2_error_codes.schema.json` 与 `error_codes.schema.json` 零改动）**。
- **下游适配**：对 `source` 做穷举 `switch` 的消费者需补 `independent_llm` 分支（通知项，不阻断）；对 `event.type` 做闭集校验的消费者需接受 `feedback` / `calibration.affect`。
- 版本序列：`1.18.0` → `1.19.0`（MINOR）。

## [1.18.0] - 2026-12-12

### 变更内容

- **数据契约新增（MINOR）**：新增 `schema/motivation_v2.schema.json`（draft-07，15 个 definitions，`$id: https://cx-s.local/specs/implement-motivation-affect-engine/contracts/core/motivation_v2.schema.json`；2026-12-13 起与 CX-S 同字节）
  - 4 个公共原语：`nonEmptyId` / `timestamp` / `unitInterval` / `evidenceRef`
  - 11 个 CX-O 侧定义集与 CX-S 侧定义集（`event` / `need` / `episode` / `jevQuestion` / `jevResult` / `issuedBinding` / `precheckResult` / `precheckResponse` / `bindingCore` / `bindingContext` / `deletionReceipt` 等）
  - 落盘口径：CX-S spec `contracts/core/motivation_v2.schema.json` 的同字节复本，**已与 CX-S 同字节**（`$id` 亦保留 CX-S 口径，不本地化）；跨仓解析靠**本地 store 注册表**（`{$id: 文档}` 注入 `jsonschema.RefResolver`），不依赖 URL 可达。原"按 CX-O 命名空间改写 `$id`"的描述已作废，见本章末尾「2026-12-13 修正」
- **数据契约新增（MINOR）**：新增 `schema/motivation_v2_ext.schema.json`（draft-07，20 个 definitions，`$id: https://cx-s.local/specs/implement-motivation-affect-engine/contracts/core/motivation_v2_ext.schema.json`；2026-12-13 起与 CX-S 同字节）
  - 承载 `intent` / `directionChoice` / `directionSelection` / `needsCatalog` / `needDescriptor` / `deletionCounts` / `effectiveMode` / `visualEvidence` / `a10Attestation` / `a10Coverage` / `steerAck` 与 8 类 `eventPayload` 判别联合
  - 与 `motivation_v2.schema.json` 互为跨文档 `$ref` 目标（主 → ext 9 处、ext → 主 4 处），两份文件必须同批存在且同目录
- **配置契约新增可选子节（MINOR）**：`schema/autonomy_config.schema.json` 的 `properties` 新增 `motivation_v2` 子对象（11 键）
  - 9 个共享键：`mode`（`off`/`observe`/`shadow`/`enabled`，默认 `shadow`）/ `prompt_context_enabled` / `tts_enabled` / `steer_enabled` / `visual_influence_enabled` / `cx_agent_mapping`（值整数 ≥ 1，空对象=禁止注入、不回落 1）/ `cx_s_base_url`（**不写 `format: uri`**，允许显式空串）/ `event_retention_days`（1..3650，默认 30）/ `deletion_slo_target_s`（常量 60..60，默认 60，不是可放宽的删除超时）
  - CX-O 侧新增 2 键：`needs_overrides`（键集限 `need_id` 八值枚举，覆盖体 `minProperties: 1`，12 个覆盖字段按 `needDescriptor` 同名字段展开为字面值域且不设默认值）/ `affect`（`event_emit_enabled` / `appraisal_enabled`，均默认 `false`）
  - **旧 11 个顶层键与根 `additionalProperties: false` 均未变**（`enabled` / `auto_start` / `agent_id` / `loop_interval_minutes` / `rss_sources` / `search` / `schedule` / `platforms` / `permissions` / `safety` / `store_path`）；子节全部可选，整节缺省等价全默认
  - 9 个共享键与 `needs_overrides` 的值域在本文件**字面展开**：CX-O 的 `autonomy_config.schema.json` 不得保留指向 CX-S 仓文件的 `$ref`（跨仓 `$ref` 不可解析）
- **错误码契约新增（MINOR）**：新增 `schema/motivation_v2_error_codes.schema.json`（38 码）
  - 每码含 `code` / `producer` / `http` / `retry` / `action`，可选 `parent_code`（6 码有父级：`image_invalid` / `image_too_large` / `image_unsupported_type` / `images_unsupported` → `main_visual_unavailable`；`model_mismatch` / `compat_mismatch` → `model_incompatible`）
  - `retry` 只取六个受控枚举值且**逐码唯一、不按父子继承**：`no` / `same_request_limited` / `after_repair` / `rearbitrate` / `safe_restart_once` / `poll`
  - **未修改** `schema/error_codes.schema.json`：该文件仍是种子（`_seedStage: true`、`properties: {}`、`required: []`、`_completionSkill: s0201`）。按"种子文件不承载具体实现"口径，本批以独立文件承载 38 码，待 s0201 统一定义全局错误码时再决定是否合并
- **接口契约新增（MINOR）**：新增 `interface_stub/cxo_motivation_v2.pyi`（38 行）
  - 5 个类型：`MotivationV2Error`（唯一异常基类，`retry` 取六值，`details` 禁含堆栈/原图原文/API key）/ `AutonomyMotivationV2Config.validate` / `EventStore` / `AffectPolicy` / `CxoAffectClient`
  - `AffectPolicy.arbitrate` 收 CX-O 求交结果 `effective_mode` + `mode_cause`，**不收配置原文 `mode`**（传原文即违约）
  - 有意差异：类名加 CX-O 前缀（`CxoAffectClient`）；未声明 `MotivationReducer` / `DecisionRuntime` / `ExecutionHasher` / `JevJudge`（CX-S 侧或纯内核，CX-O 无对端）；配置类只声明 `validate`，不复制 9 字段清单，避免形成第三份字段真相
- **预生成 Mock 新增**：新增 `pre_generated_mock/motivation_v2/`（33 个夹具 = 主目录 18 + `ext/` 15，另附 `index.json` 汇总表）
  - 夹具顶键固定 `scenario` / `input` / `expected`；`index.json` 保留场景名 → 文件 / 分组 / 内嵌契约 definition 的映射，并登记 `already_implemented_in_provider`
  - `a10.ok` / `a10.tampered` 显式带 `is_real_artifact: false` + `artifact_note`，`index.json` 对应条目记 `truth_source: "placeholder"`——**不得据此认定生产 A10 已通过**
  - 落盘副本的 `index.json` 把 `contract` / `schema` / `ext_schema` 三个指针改指本仓 `schema/` 落点（原值为 spec 目录相对路径，在 `public/` 下会失效），并新增 `landed_from` 记录来源路径
- **运行时模型同步（同批，不加新契约版本）**：`CX-O-SERVER/server/autonomy/config.py::AutonomyMotivationV2Config`（+ `AutonomyMotivationV2AffectConfig`）与 `CX-O-SERVER/server/config.py::AutonomyMotivationV2Section`（+ `AutonomyMotivationV2AffectSection`）逐字段同构落地，`AutonomyConfig` / `AutonomySection` 各增 1 个 `motivation_v2` 字段

### 变更原因

- spec `implement-motivation-affect-engine` 契约冻结（`HUMAN-CONTRACT-FREEZE`，ASK-15 人类批准）后，按 `contracts/LANDING.md` §4 落盘顺序 ⑤⑥ 执行：先把 CX-S spec `contracts/core/` 与 `contracts/mock/scenarios/` 的已冻结草案落进 CX-O `public/`，再更新本 CHANGELOG。
- 落盘动机：CX-O 是 `need` / `episode` / `event` / `intent` 的运行期真相（`LANDING.md` §1.1–§1.2），三层契约不落 `public/` 则下游（T3 EventStore / T5 reducer / T8 仲裁 / T11 入口）只能各自脑补边界（rules-3 §四/§五）。
- `motivation_v2` 采用**子节**而非平铺 9 键：① 不污染 `autonomy` 顶层命名空间（11 → 20 会让前端表单与管理面白名单逐键维护成本翻倍）；② `extra="forbid"` 下子节只增 1 个字段，平铺要增 9 个字段，任一键名拼错即 `UnifiedConfig` 实例化失败、主服务起不来（历史 `budget` 事故同型）；③ 与 CX-S `MotivationV2Config` 同构，后续 13 个同源键可零破坏续加；④ `mode` 与既有 `enabled` / `auto_start` 是两套启停语义，子节隔离避免同名字段散落两处。
- A1（schema）与 A2/A3（两处 Pydantic 模型）**必须同批**：`tests/test_autonomy_builtin_migration.py::test_sections_mirror_engine_config_fields` 对两侧字段集做双向断言，只改一侧即失败；且"节有、引擎无"会让 `_load_effective_autonomy_config` 的 `ValidationError` 被兜底捕获而**静默回退全默认**（用户 `enabled=true` 一并丢失）。

### 影响范围

- **MINOR（纯新增）**：不阻断既有模块。`autonomy_config.schema.json` 仅追加 1 个可选子节，旧 11 键、`additionalProperties: false`、无 `required` 三项不变量均未变——`{}`、`{"enabled": true}` 等旧实例继续合法。
- 在盘 `CX-O-SERVER/config.json` **不需要补键**：`Settings._load_config` → `UnifiedConfig(**merged)` 与 `server/autonomy/config.py::load_config` 的 `model_validate` 都会按默认值自动补齐；`save_config` 走 `model_dump()` 全量快照，任意一次保存 / `PUT /autonomy/config` 会把新子节连默认值一起写回，故"不补"只是过渡态。反向注意：手工补键时键名必须与 `extra="forbid"` 模型完全一致，**多一个键即启动失败**。
- 未接线语义：`mode` / `steer_enabled` / `visual_influence_enabled` / `cx_s_base_url` / `cx_agent_mapping` / `event_retention_days` / `deletion_slo_target_s` 在 CX-O **当前零消费点**，本批只做配置承载，不改任何门控——`setup_autonomy` 仍只看 `enabled`。
- `ADMIN_CONFIG_UPDATE_WHITELIST["autonomy"]`（`server/core/admin/control_plane.py`）是显式白名单，**未随模型扩张**：`config.update autonomy.motivation_v2.*` 返回 `ADMIN_CONFIG_FIELD_NOT_ALLOWED`；如需热改须另行登记（本批未纳入）。
- `autonomy.enabled` / `auto_start` 与 `mode` 的求交规则（fail-closed、只压不上抬）已由 `motivation_v2_ext.schema.json#/definitions/effectiveMode` + `contracts/core/compatibility_matrix.md` §5 的 8 组表定义，但 CX-O 侧 `resolve_effective_mode` 实现**未开始**。
- 版本序列：`1.17.0` → `1.18.0`（MINOR）。

#### 2026-12-13 修正（`$id` 与跨仓解析口径）

> 本节**只修正上方条目中关于 `$id` 的描述**：不改任何 schema 字节、不新增契约版本、不删除上方历史记录。

- **事实**：F-07 修复后（GN-004 阶段审查 `ec42137d` → 复验 `620e8b39`），本仓 `schema/motivation_v2.schema.json`、`schema/motivation_v2_ext.schema.json`、`schema/motivation_v2_error_codes.schema.json` **已与 CX-S 同字节**，`$id` 一律保留 CX-S 口径，不再改写为 `https://cx-o/...` 命名空间。
- **三对 SHA256（两仓同名文件各自相等，2026-12-13 实测）**：
  - `motivation_v2.schema.json` = `1d36b29e9d9bd4898f966de627c4cc05cccdfd5ef7bde8510532ab4b7ab5c286`
  - `motivation_v2_ext.schema.json` = `b3a80d53bc6aafffeb0fd3105cfde047e0d42a1b38b3af31bb809428022dc89d`
  - `motivation_v2_error_codes.schema.json` = `2b7044ba7a5df60d637a38b62cc6ac0e36a14c39a60ee5cdae1540cf13bbca22`
- **跨仓解析**：靠**本地 store 注册表**（把 `{$id: 文档}` 注入 `jsonschema.RefResolver` 的 store），ext 中的相对 `$ref` 按引用方 base URI 与 store 键命中；**不依赖 URL 可达、不做网络解析**。store 未注册该 `$id` 时应显式失败（`_RefResolutionError`），不得退化为联网解析。
- **修正原因**：原描述基于"两仓同 `$id` 会在同一 registry 内冲突"的假设；实际解析走 store 注入而非 URL 解析，改写 `$id` 反而使两仓字节不同、同一契约出现两套身份（详见 CX-S `contracts/LANDING.md` §5.4）。
- **影响范围**：仅本文档描述。三份 schema 的字段、枚举、必填性、`$ref` 图零变化；`motivation_v2_error_codes.schema.json` 在 CX-O 侧原先缺失的 `motivationV2Error` 包装定义与顶层 `$ref` 已随整文件覆盖一并补齐（属 F-07 修复范围，非本次文本修正）。
- **回退**：如需回退本节，只恢复上方两处 `$id` 文案即可，不影响任何字节或校验语义。

## [1.17.0] - 2026-11-22

### 变更内容

- **数据契约新增（MINOR）**：新增 `schema/dreamtalk.schema.json`（@version 1.0.0，draft-07，`$id: https://cxo.local/schema/dreamtalk.schema.json`）
  - 5 个辅助 definitions：`mode`（memory / wild / dreamless）/ `status`（active / ended）/ `speaker`（director / dreamer / awakened）/ `emotion_residue`（valence -1~1 + arousal 0~1，二字段必填）/ `error_codes`（8 个 `DREAMTALK_*` 错误码）
  - 3 类实体：`dreamtalk_session` / `dreamtalk_turn` / `dreamtalk_recall`，顶层 `oneOf` 三选一；摘要标题 maxLength 12、余韵 maxLength 120
- **接口契约新增（MINOR）**：新增 `interface_stub/dreamtalk_service.pyi`
  - `DreamTalkService` 9 个公开方法（`start_session` / `interject` / `advance` / `wake` / `get_session` / `list_sessions` / `get_recall` / `list_recalls` / `get_status`），`CONTRACT_VERSION = "1.0"`
  - 6 个端口协议：`LLMClient` / `MemorySource` / `SessionStore` / `RandomSource` / `Clock` / `EventSink`（`SessionStore` 含 `get_turns` / `last_mode` 以支撑回合读取与自动模式衰减）
  - 6 个异常类：`DreamTalkError`（400）基类 + `SessionNotFound`（404）/ `SessionEnded`（409）/ `NoMemoryMaterial`（422）/ `InvalidMode`（422）/ `StoreError`（500，CX-O 扩展）
- **配置契约新增（MINOR）**：新增 `config_template/dreamtalk_config.json`（16 个配置键，每个 property 带 default，`additionalProperties: false`；`model` 默认 `dream`，`db_filename` 默认 `dreamtalk.db`）
- **预生成 Mock 新增**：新增 `pre_generated_mock/mock_dreamtalk_service.py`（`MockDreamTalkService`，9 个公开方法，与 `.pyi` 同名同参，覆盖 memory / wild / dreamless 三模式）
- **测试套件新增**：`CX-O-SERVER/tests/test_dreamtalk_contract.py`（三层契约 + Mock 静态面；`--full` 模式在真实实现就位后校验签名与异常映射，未就位时明确 SKIP）

### 变更原因

- spec `sync-cxd-dreamtalk` 实施：把上游 DreamTalk 双 LLM 梦境能力回装到 CX-O，先按 s0201/s0202 冻结三层契约与稳定 Mock，使后端内核、API 路由与前端可在实现落地前并行开发（rules-3 §四/§五）。
- 人类显式授权（批准 spec `sync-cxd-dreamtalk`）：`public/` 仅新建上述 4 个文件 + 追加本 CHANGELOG 条目与 `interface_stub/STUB_INDEX.md` 索引段，不修改任何既有契约正文（`dream_config.schema.json` / `dream_status.schema.json` / `interface_stub/dream.pyi` 均未改动）。

### 影响范围

- **MINOR（纯新增契约）**：不阻断既有模块；4 个文件独立于现有 schema / .pyi / config / 预生成 Mock。
- `public/pre_generated_mock/__init__.py` 未修改；消费方直接按模块路径导入 `mock_dreamtalk_service.py`。
- 旧梦境契约保留：`GET /api/dream/status` 与 `GET/PUT /api/dream/config` 仍按旧契约工作；`dream.pyi` 不再被 API 消费，仅作历史契约留档。
- 版本序列：`1.16.0` → `1.17.0`（MINOR）。后续 `DreamTalkService` 真实实现落地时按 `.pyi` 签名对齐，不改既有契约。

## [1.16.0] - 2026-11-21

### 变更内容

- **数据契约新增（MINOR）**：新增 `schema/knowledge.schema.json`（@version 1.0.0，draft-07，`$id: https://cxo.local/schema/knowledge.schema.json`）
  - 6 个 definitions：`parse_status`（5 状态枚举）/ `item_type`（doc_chunk、experience）/ `error_codes`（8 个全局错误码）
  - 3 类实体：`knowledge_document` / `knowledge_item` / `knowledge_search_hit`，顶层 `oneOf` 三选一
- **接口契约新增（MINOR）**：新增 `interface_stub/knowledge_service.pyi`
  - `KnowledgeManager` 10 个公开方法 + `__init__`（共 11 个类签名）
  - 模块级 `parse(source_path, filename, mime, config=None) -> "ParseResult"`
  - 7 个异常类（仅类头，无方法）：`KnowledgeError` / `KnowledgeValidationError` / `KnowledgeParseError` / `KnowledgeUnsupportedMediaError` / `KnowledgeStoreError` / `KnowledgeASRUnavailableError` / `KnowledgeFFmpegUnavailableError`
- **配置契约新增（MINOR）**：新增 `config_template/knowledge_config.json`（39 个配置键，每个 property 带 default，`additionalProperties: false`；`collection_prefix` 默认 `CXOKnowledge`）
- **预生成 Mock 新增**：新增 `pre_generated_mock/mock_knowledge_service.py`（`MockKnowledgeService`，10 个公开方法，与 `.pyi` 同名同参）
- **测试套件新增**：`CX-O-SERVER/tests/test_knowledge_contract.py`（三层契约 + Mock + 日志可验证性用例）

### 变更原因

- spec `sync-cxhms-knowledge-base` 实施：将 CXHMS 已冻结的模块11 独立知识库三层契约同步为 CX-O 口径（`server/core/knowledge/` 路径、`CXO` 前缀），使 CX-O 在不复制实现的前提下先获得可并行开发的契约与 Mock 支点（rules-3 §四/§五）
- 人类显式授权（批准 spec `sync-cxhms-knowledge-base`）：仅新建上述 4 个 public 文件 + 追加本 CHANGELOG 条目与 `interface_stub/STUB_INDEX.md` 索引行，不修改 `public/` 既有正文

### 影响范围

- MINOR 变更（纯新增契约）：不阻断既有模块。4 个文件独立于现有 schema / .pyi / config / 预生成 Mock
- `public/pre_generated_mock/__init__.py` 未修改；消费方直接按模块路径导入 `mock_knowledge_service.py`
- 版本序列：`1.15.0` → `1.16.0`（MINOR）。后续 `KnowledgeManager` 真实实现落地时按 `.pyi` 签名对齐，不改既有契约

## [1.15.0] - 2026-09-30

### 变更内容

- **数据契约变更（MINOR）**：`schema/autonomy_state.schema.json` —— 顶层新增可选 `focus` 对象（`required: [topic, level]`，`additionalProperties: false`）：`topic` 为"当前最想探索的具体事物"（空串＝暂无明确焦点），`level` 为对该对象的兴趣强度 0-1。`motivations` 四标量与其余字段未动。
- **数据契约变更（MINOR）**：`schema/autonomy_action.schema.json` —— 新增可选 `focus` 对象（同形状），承载"LLM 每轮在规划输出中自报的本轮关注对象"；缺省表示沿用上次焦点。既有 5 字段与 `required: [action]` 未动。
- **未改动**：`schema/autonomy_audit.schema.json` —— 审计面 `motivations` 仍为四标量，focus 刻意**不入**审计条目（避免 `additionalProperties: false` 违约与审计面噪声）。
- **接口契约变更（PATCH）**：`interface_stub/cxo_autonomy.pyi:80` —— `get_status()` docstring 的"状态/动机/**预算**/最近行动"更正为"状态/动机/**焦点**/最近行动"（"预算"系上一单 `remove-autonomy-budget-and-gates` 删除预算能力后的遗留措辞；"焦点"对齐本单新增的 `focus`）。**签名/参数/返回类型/异常零变更**；同批镜像同步 `server/autonomy/main.py:92`、`server/autonomy/main.py:238`、`docs/CXFC开发文档.md:130` 三处工具/技能描述文字（非契约文件）。

### 变更原因

- 人类指令「修复，并且 curiosity 到底是"越高越想探索"才正确（并且应该是针对某个事物的）」——修复 CX-O-Autonomy 动机退化为纯时间函数（4 个行为反馈入口 `record_info_ingestion` / `record_interaction` / `record_activity` / `record_material` 在生产代码零调用，约 20h 后饱和）并确立 curiosity 方向语义。
- 契约侧依据 ASK-20260928-01 三项裁决：① curiosity 保持标量、新增 `focus` 字段；② 语义落地＝提示词 + 软阈值收敛候选；③ 对象来源＝LLM 每轮自报。`autonomy_state.schema.json` 授权来自 ASK-20260928-01；`autonomy_action.schema.json` 授权来自本轮 **ASK-20260930-01**（选择题判定「授权同批改 action 契约」）——规划器输出受 `additionalProperties: false` 约束，focus 若不入契约会造成实现/契约静默漂移。
- 按 s0601 契约变更适配流程执行（差异摘要、影响面分级、阻断项、同步顺序、回退锚点见 `.trae/documents/20260930_模块0_修复动机接线与焦点语义.md` 第零章）。

### 影响范围

- **MINOR（纯新增可选字段）**：两份契约新增字段均非必填，既有合法实例（含 `test_autonomy_contracts.py` 最小合法实例、`test_autonomy_skeleton.py` 状态快照断言）全部继续通过。
- **消费方同步（同批）**：`server/autonomy/models.py`（`AutonomyFocus` + `AutonomyState.focus`）、`server/autonomy/manager.py`（`focus` 属性 + `get_status()` 输出）、`server/autonomy/core/motivation/state.py`（`focus_topic` / `focus_level` / `set_focus` + `motivation_state.json` 落盘恢复）、`server/autonomy/core/planner/action_planner.py`（focus 透传 + 动机方向语义提示词）、`server/autonomy/core/loop/autonomy_engine.py`（focus 注入上下文 + 回写持久化 + 行为反馈接线）。
- **心跳行为配对与四维非零下限（非契约面，随本单同批落地）**：`server/autonomy/core/motivation/state.py` —— ① 新增 `record_creation()`（`creative_consume_ratio=0.5` 比例式），引擎对 `write_memory`/`write_diary` 成功分派，与 `record_material`（素材 +0.10）配对，消除 `creative_drive` 只升不降被钉在 1.0 的单向结构锁；② **四维统一正下限 `motivation_min=0.02`**（`_clamp_motivation` 覆盖构造 / load / tick / 全部行为反馈），使 **0 边界在四维上均不可达**；③ **curiosity / social_need 的单次行为回落语义由固定扣减改为比例式**（`info_ingestion_ratio` / `social_interaction_ratio`，默认 0.30；原 `info_ingestion_drop` / `social_interaction_drop` 固定扣减已移除），与 `creative_consume_ratio` 口径统一；三个比例系数上界均为 `_MAX_RATIO=0.99`（严格 < 1）。**此变更不改任何契约字段**（下限 0.02 与比例语义均落在契约 [0,1] 与既有字段内），亦不改 `MotivationState` 之外的调用签名；但属**既有默认参数语义的变更**（单次回落幅度由绝对量变为比例），第三方若依赖旧幅度需按本条对齐。
- **前端同步（原计划不改，后经交付轮落地并闭合）**：`APP-Frontend` 的 `AutonomyStatusActive` / `AutonomyPage.tsx` 已于**交付轮**同步 `focus`（`types.ts` 新增 `AutonomyFocus{topic,level}` 与 `focus?`；`AutonomyPage.tsx` 新增「当前焦点」区块＝topic + 兴趣强度进度条，空焦点显示占位；`zh-CN.json` / `en-US.json` 各补 3 词条，附 2 例单测）。原 2026-09-30 冻结时点判定为"不改"（TS 接口为编译期声明，响应多一个键不构成运行时破坏；且用户长期约束「管理界面不应在前端呈现」），交付轮经人类指令「处理 focus 展示问题，修复语言不对称，然后交付」转为落地；该项"未闭合"已随交付闭合（人类于 2026-10-02 显式授权修正本条表述）。
- **运行态数据**：`server/autonomy/data/motivation_state.json` 现有饱和值（`1.0/1.0/0.0/0.0`）不手工改写，接线后首个成功行动即自愈；旧文件缺 `focus` 键时按空焦点恢复（向后兼容）。

### 闭合判据

- [x] 2 份契约实体修订并通过 `json.load` 解析校验（**JSON OK**）
- [x] `focus` 未泄漏进审计契约与审计条目（`autonomy_audit.schema.json` 零改动；`TestAutonomyFocusContract::test_audit_motivations_still_rejects_focus` 反断言通过）
- [x] 后端定向回归 + 全量回归全绿（最终实测：定向 `-k "autonomy or planner or admin or config or dream"` → **1163 passed / 0 failed**；全量 `pytest tests -q` → **5206 passed / 0 failed**，较上一单基线 5162 恰增本单新增的 44 例；清理轮后复跑）
- [x] 4 个行为反馈入口（`record_info_ingestion` / `record_interaction` / `record_activity` / `record_material`）+ 创作消费侧 `record_creation` 在生产代码均有调用点（`autonomy_engine.py:416/418/420/422/424`；修复前四入口为零调用）
- [x] 模型↔契约字段对齐锁定（`test_pydantic_models_align_with_contract`：`AutonomyAction`/`AutonomyState` 字段集与两份 schema 一一对应）
- [x] 四维 0 边界不可达锁定（`TestCreationConsume` 5 例 + `TestMotivationNonZeroFloor` 3 例：构造与 load 下限 / 200 轮"tick+摄入+互动+活动+素材+消费"全路径穷举四维均 ≥ 下限 / 下限可注入；另有只取素材钉死 1.0 vs 有消费则解除、交替稳态 = +0.10、比例式回落渐近不触 0）

> ✅ **交付状态：已交付（2026-10-02）**。本条对应的变更单 `fix-motivation-feedback-and-focus` **实现、验证、交付全部闭合**。关键证据：后端全量 `pytest tests -q` → **5206 passed / 0 failed**；前端三重闸门 **PASSED** → 有效证据目录 `.trae/documents/test_reports/frontend_gate_20261002_110021/`（93 文件 / 776 用例 + `tsc` EXIT=0 + Playwright 2 passed + Mock 10/10；早先两轮闸门目录 `…20261001_152258` / `…20261001_131252` 因后续改动失效，仅作历史留痕）；GN-004 独立审查累计 **十轮**全部警示放行（第十轮＝交付前审查，判定"可交付、无阻断"）。**交付范围**：契约 [1.15.0]（`focus` 字段）+ 动机反馈接线与焦点语义 + 三轮遗留项清理 + 交付轮前端 focus 展示与语言对称修复。变更单与全部审查记录见 `.trae/documents/20260930_模块0_修复动机接线与焦点语义.md`（§5.10 交付记录）。

## [1.14.0] - 2026-09-27

### 变更内容

- **数据契约变更（MAJOR）**：`schema/autonomy_state.schema.json` —— 删除 `daily_budget_used_tokens`、`budget_reset_date` 两个属性（字段删除）。`status` 枚举 `["running","paused","sleeping"]` 与其余字段未动。
- **配置契约变更（MAJOR）**：`schema/autonomy_config.schema.json` —— 删除 `budget` 节（原含 `daily_token_limit` / `daily_llm_calls_limit` / `cost_alert_threshold` / `overspend_mode` 四字段，整节移除）。`additionalProperties: false` 保持不变，删除后契约面与实现键集一致。
- **接口契约变更（MAJOR）**：`interface_stub/cxo_autonomy.pyi` —— 删除 `AutonomyBudgetExceededError` 类与错误码枚举中的 `AUTONOMY_BUDGET_EXCEEDED`。
- **配置实体同步（非契约文件）**：`CX-O-SERVER/config.json` 的 `autonomy.budget` 块删除——`AutonomySection` 为 `extra="forbid"`，不清理在盘配置会导致 UnifiedConfig 加载失败、服务无法启动（本单实测确认该键存在）。

### 变更原因

- 用户指令「预算记账 → manager 门控 → killswitch 需要删除（对于这个纯本地项目不需要）」，经 AskUserQuestion 三项裁决（ASK-20260927-02）：① 删除深度＝连组件与死代码一起删（该选项显式授权修改 `public/`）；② 前端「启用/禁用/暂停」入口保留、语义改为任务级启停；③「用户在线休眠」行为保留、改由引擎内标志承载。
- 契约删除与实现删除必须同批：`additionalProperties: false` 下，若响应仍返回已删属性即违约。
- 按 s0601 契约变更适配流程执行（影响面分级、同步顺序、回退锚点见 `.trae/documents/20260927_模块0_删除自主预算与门控闸门.md` 第零章）。

### 影响范围

- **MAJOR（字段/接口删除）**：依赖 `daily_budget_used_tokens` / `budget_reset_date` / `autonomy.budget.*` / `AutonomyBudgetExceededError` 的下游必须同步。本仓内消费方：`server/autonomy/{manager.py,config.py}`、`server/config.py`（`AutonomyBudgetSection`）、`server/core/admin/control_plane.py`（白名单四项）、前端 `AutonomyPage.tsx` / `api/types.ts` / i18n×2 / `useWebSocket.ts` / `GlobalToast.tsx` —— 同批同步删除。
- **删除的组件**：`server/autonomy/safety/killswitch.py`、`server/autonomy/safety/budget/`（整体）。
- **额外交互语义变更（非契约面）**：`POST /api/autonomy/control` 的 `pause`/`disable`/`resume`/`enable` 由「轮级跳过」变为「真正 start/stop 后台循环任务」；`admin_control` 的 config.update 白名单随之收敛（`budget.*` 四项移除）。
- **不受影响**：`autonomy_action.schema.json`、`autonomy_audit.schema.json`（`cost_tokens` 字段保留，仅不再记账）、梦境契约、`status` 枚举取值。
- **保留不删（运行态数据）**：`server/autonomy/data/killswitch.json`、`token_ledger.json`（不再被读取，删除不可逆故保留）。

### 闭合判据

- [x] 3 份契约实体修订并通过 JSON/ast 语法校验（`json.load` ×2 + `ast.parse` ×1 通过）
- [x] `GET /api/autonomy/status` 快照仍通过 `autonomy_state.schema.json` 校验（`tests/test_autonomy_skeleton.py`/`test_autonomy_router.py`/`contracts` 均断言预算字段不存在且状态快照合规）
- [x] 后端定向回归全绿（`-k "autonomy or admin or config or dream"` → **1119 passed / 0 failed**；全量 `pytest tests -q` → **5162 passed / 0 failed**）
- [x] 前端 `tsc --noEmit`（EXITCODE=0）+ vitest（92 files / 771 passed）+ playwright（2 passed）+ Mock 回归（13/13）——s0402 三重闸门 PASSED，证据 `.trae/documents/test_reports/frontend_gate_20260930_163635/`
- [x] 全仓 `killswitch` / `token_ledger` / `budget` 残留引用清零（四类形态核验：import / 属性访问 / 类与字段定义 / 测试正向构造；余下仅为说明性注释、反断言与运行态历史数据）

## [1.13.0] - 2026-09-05

### 变更内容

- **配置契约变更（MINOR）**：`config_template/radix_config.json` v1.2.0→1.3.0——`vision_enhanced` 段补 6 个帧过滤字段（`frame_filter_enabled` 默认 false、`filter_vlm_endpoint`/`filter_vlm_model` 默认空串、`filter_context_messages` 1-20 默认 6、`filter_timeout_seconds` 2-30 默认 8.0、`filter_fail_mode` ∈ passthrough|discard 默认 passthrough），新增 `face_match` 段 7 字段（`enabled` 默认 false、`provider` ∈ local|external 默认 local、`endpoint`/`model_root`/`store_path` 默认空串、`sim_threshold` 0.2-0.8 默认 0.45、`max_faces_per_frame` 1-8 默认 4）。默认值均对齐 `server/config.py` `VisionEnhancedConfig`/`FaceMatchConfig` 与 `_auto_fill_radix_config` 越界回退。
- **接口契约变更（PATCH）**：`interface_stub/vision.pyi` 新增 `@version` 注记 1.0.0→1.0.1——追加帧过滤三态契约 `FrameFilterDecision`（action ∈ forward|summarize|discard、summary、reason、importance ∈ low|medium|high、degraded）、`FilterFrameRequest`（image/agent_id/source/ts）、`FilterFrameResponse`（action/summary/reason/importance/degraded/face_labels/filter_active）三模型声明，docstring 说明三态语义（forward 转发主 LLM / summarize 仅摘要沉淀 / discard 筛除；降级时按 filter_fail_mode=passthrough 恒 forward）。纯新增声明，未删除/未改动既有内容。
- **接口契约新增（MINOR）**：`interface_stub/face.pyi` 新增（@version 1.0.0）——`FaceProfileService`（register/match/list_profiles/delete_profile 异步四方法 + get_status 同步状态查询）+ `FaceServiceUnavailable` 异常 + `get_face_profile_service` 工厂函数，全部签名带中文 docstring（参数/返回/异常说明）。
- **数据契约新增（MINOR）**：`schema/face_profile.schema.json` 新增（draft-07，`_seedStage: true` 待 s0201 补全）——人脸档案存储文件结构：`version`（string）+ `profiles` 数组（每条 `name`/`embedding`/`created_at` 三必填），约束 radix_config.face_match.store_path 指向的持久化文件。

### 变更原因

- spec `add-vlm-frame-filter-face-match`（VLM 帧过滤 + 人脸档案匹配）Task 1 契约与配置层冻结：后端 `VisionEnhancedConfig` +6 字段、`FaceMatchConfig` 新节、ENV_KEY_MAP +13 键（CXO_VISION_FRAME_FILTER_* 6 键 + CXO_FACE_* 7 键）、`_auto_fill_radix_config` 越界回退已同步落地，public/ 契约面同步对齐实现。5 份 public/ 文件均在 spec 授权清单内，已获人类显式批准。

### 影响范围

- 影响域：主动视觉（帧过滤）与面部匹配两功能；全部为 MINOR/PATCH 级纯新增，向后兼容，不阻断既有下游。
- `frame_filter_enabled`/`face_match.enabled` 默认 false（零侵入）：既有部署行为不变；新字段带默认值，Pydantic auto_fill 兜底不受影响。
- `radix_config.json` 根级 `additionalProperties: false` 保持，`face_match` 已入 properties，契约面与实现键集一致；`vision.pyi` 既有声明未动。
- 下游待实现（后续 Task）：`server/core/vision/frame_filter.py`（FrameFilter 判定器）、`server/core/face/profile_service.py`（FaceProfileService 实现，须严格匹配 face.pyi 签名）、`POST /api/vision/frame` 路由与 face 路由挂载。

### 闭合判据

- [x] 5 份契约文件落盘（radix_config.json + vision.pyi 修改，face.pyi + face_profile.schema.json 新增，CHANGELOG 记录）
- [x] 2 份 JSON 契约 json.load 解析通过；2 份 .pyi 通过 ast 语法校验
- [x] config 冒烟验证通过（UnifiedConfig 默认值 + FaceMatchConfig 挂载）；定向单测结果记录于任务报告

## [1.12.0] - 2026-09-04

### 变更内容

- **接口契约变更（MINOR）**：`interface_stub/cx_admin.pyi` v1.0.2→1.1.0——登记管理面遥测增强三端点（GET /admin/telemetry 四组遥测聚合 readonly、GET /admin/config-whitelist 白名单边界回显 readonly、PUT /admin/logging/level 日志级别热调 operator）与 AdminAuth 安全计数器（认证失败/限流触发/重放拦截）；config.update 白名单扩展（limits.context.* 7 字段/limits.memory.*/logging.level/system.debug/executor 显式 3 字段含上界校验/autonomy·dream 标量节）。来源：spec `.trae/specs/enhance-admin-telemetry/`（人类批准，GN-004 计划审查警示放行）。
- **说明**：`schema/admin_control.schema.json` 本轮无需变更——config.update 的 params.additionalProperties 已开放（@1.1.0 既有），telemetry/config-whitelist 为 GET 端点不经 control 域分发。

## [1.12.0] - 2026-09-04

### 变更内容

- **数据契约变更（MINOR）**：`schema/admin_control.schema.json` @version 1.1.0——target 枚举追加 `prompt`（提示词装配只读域）、action 枚举追加 `preview`（readonly 级只读动作），ADDITIVE 值扩展，既有枚举值全部保留（`update` 原已存在未动）。来源：spec `.trae/specs/enhance-cxfc-admin-and-integrate-dream/`（人类批准，GN-004 两轮审查），实现于 Task 3（control_plane prompt.preview 域）。连带：`interface_stub/cx_admin.pyi` v1.0.1→1.0.2 PATCH 头注登记同批新端点（POST /api/admin/prompt/preview、GET/PUT /api/admin/model-context）。
- **说明**：CXFC capability 声明（memory/physio）经确认无独立契约文件，在代码层 `server/core/cxfc/models.py` capabilities 列表声明，不新建 public/ 契约。

## [1.11.0] - 2026-08-30

### 变更内容

- **接口契约变更（PATCH）**：`interface_stub/template_engine.pyi` v1.0.1→1.0.2——清理 `TemplateRecord` docstring 内残留的悬空 schema 引用（该 schema 文件不存在，v1.9.0 仅修正了头部 @see），改指实现位置 `server/core/template_engine/template_engine.py`。连带同步：`pre_generated_mock/mock_template_engine.py` 5 处注释引用（:4/:15/:54/:89/:155）与 `pre_generated_mock/README.md` Mock 清单表格行，全部改指实现位置。
- **配置契约变更（PATCH）**：`config_template/settings_json.schema.json`（新增 `@version` 注记 1.0.0→1.0.1）——`_sourceOfTruth.primary` 由不存在的 `c:/CX-O/config/settings.json` 改指实际加载点 `c:/CX-O/CX-O-SERVER/config/settings.json`（对齐 `server/api/routers/config.py:61/:76` 经 `_PROJECT_ROOT` 解析）；`note` 补第 5 子段 `adaptive_polling`（真源文件 :21-27 实存）并登记加载点。
- **配置契约变更（PATCH）**：`config_template/default_yaml.schema.json`（新增 `@version` 注记 1.0.0→1.0.1）——`_sourceOfTruth.primary/secondary` 指向的 `c:/CX-O/config/default.yaml` 与 `c:/CX-O/config/validation.py` 均不存在，指针改指实现位置 `c:/CX-O/CX-O-SERVER/server/config.py` 并加注"源已并入 UnifiedConfig（约 :1053），本契约待 s0201 重建"。
- **接口契约变更（PATCH）**：`interface_stub/memory.pyi` v1.1.0→1.1.1——三处存根签名与实现（`server/api/routers/memory.py`）对齐，修正此前 str 笔误，无运行时影响：`update_memory` 改 `(memory_id: int, request: MemoryUpdateRequest)`（对齐 :366-367；新增 `MemoryUpdateRequest` 模型对齐 :90-97）、`delete_memory` 补 `(soft_delete: bool = True, agent_id: str = "default")`（对齐 :392-393）、`rag_search` 改实现参数序 `(query, workspace_id, limit: Optional[int] = None, agent_id)`（对齐 :445-446）。
- **配置契约变更（MINOR）**：`config_template/radix_config.json` v1.1.0→1.2.0（新增 `@version` 注记）——`decision_core` 补 `rubric_path`（string，默认 "data/agents.json"）与 `audit_log_path`（string，默认 "data/distillation_logs/"），根级补 `legacy_port`（integer，默认 8011）；均对齐 `server/config.py` `DecisionCoreConfig`（:931-932）与 `RadixConfig`（:915）默认值。`additionalProperties: false` 保持不变，补齐后契约面覆盖实现全部键。
- **杂项清理（人类已授权）**：删除 `CX-O-SERVER/server/config/settings.json`（零代码引用孤儿副本；删除前 SHA256 核对与真源 `CX-O-SERVER/config/settings.json` 完全一致，哈希 AC6C45B4…97E9）。

### 变更原因

- 第十五轮质量评估 G4 契约批次：契约面与实现/真实文件漂移（悬空引用、指针指向不存在文件、存根签名笔误、契约字段窄于实现）+ 1 份孤儿副本文件，经实现证据逐条核验后执行。public/ 修改与 B4 删除已获人类显式授权（AskUserQuestion 2026-08-30 裁决"四批全修 + 删除孤儿副本"，授权记录于 `.trae/documents/20260830_模块0_第十五轮全面质量评估修复.md` §2.1）。

### 影响范围

- B1/B2/B3 均为注释/指针级修正（PATCH），不改变任何校验语义；settings_json/default_yaml 两份 schema 仍为种子阶段（`_seedStage: true`），完整 Schema 待 s0201。
- B6 存根签名对齐为笔误修正（PATCH）：实现自始如此（memory_id 为 int、rag_search query 在前），无调用方按旧存根签名调用，无运行时影响。
- B5 为纯新增可选字段（MINOR）：新字段带默认值，Pydantic auto_fill 兜底不受影响；`additionalProperties: false` 策略未改，补齐后 radix_config.json 契约面与 `server/config.py` RadixConfig/DecisionCoreConfig 键集一致。
- B4 删除零代码引用副本，真源 `CX-O-SERVER/config/settings.json` 未动。

### 闭合判据

- [x] 7 份契约/Mock/README 文件实体修订 + 1 份孤儿副本删除（删除前哈希一致性核对通过）
- [x] 3 份 JSON 契约 json.load 解析通过；template_engine 实现侧 2 份 Python 文件 ast 语法校验通过
- [x] B1 悬空数据契约名 grep 于 public/ 与 server/core/template_engine/ 残留清零（仅本文件 v1.9.0 历史条目保留历史记载）
- [x] 契约相关定向测试（pytest -k "config or template"）结果记录于任务报告

## [1.10.0] - 2026-08-30

### 变更内容

- **数据契约变更（MINOR）**：`schema/memory.schema.json` v2.0.0→2.1.0——`definitions.permanent_memory_record.source` 枚举追加 `"radix_decision"`（原枚举仅 `["user", "vision"]`，与实现缺省值冲突），description 注明 radix_decision 为 `write_with_decision` permanent 分支的缺省来源标记。对齐 `server/core/memory/mixins/decision_mixin.py:161`（`source=source or "radix_decision"`）与 `interface_stub/memory_manager_v2.pyi:43`。
- **数据契约变更（PATCH/修复级）**：`schema/distillation_log.schema.json`——修复文件物理截断（原 L183 `"exception_type": {"const": "json` 处于字符串值中间，json.load 必失败）：补全 `definitions.exceptions.json_JSONDecodeError_500` 对象（exception_type const `"json.JSONDecodeError"`，结构镜像同文件 `IOError_500`：trigger_method/behavior/reason，与日志 best-effort 非阻断语义一致），补齐 exceptions 的 `additionalProperties: false` 与全部缺失闭合括号。
- **数据契约变更（PATCH/修复级）**：`schema/distillation_session.schema.json`——修复文件物理截断（原 L261 键名中间截断，json.load 必失败）：补齐 `definitions.exceptions` 的 `additionalProperties: false` 与文件收尾闭合括号。未改动任何语义字段；`#/definitions/turn` 内部 $ref 解析验证正常。
- **Mock 对齐**：`pre_generated_mock/mock_memory_manager_v2.py` v1.2.0→1.3.0——对齐 `interface_stub/memory_manager_v2.pyi @1.1.0`：`write_with_decision` 改 4 参签名 `(content, decision, metadata=None, source=None)`、返回 `Dict{location, memory_id, rejected_id}` 三分支形状（rejected 分支 rejected_id 为 UUID 字符串、memory_id 为 None；stored 分支相反，对齐 `decision_mixin.py:102-176`）；移除 pyi 已声明删除且全仓无代码引用的 `WriteWithDecisionResult` 模型；`get_rejected_content` 排序改 created_at 降序（对齐实现 `ORDER BY created_at DESC`）；rejected 分支改以 rejected_id UUID 为表键，修复原实现分配 `_alloc_id` 后弃用导致的序号空耗。
- **Mock 对齐**：`pre_generated_mock/mock_decision_core.py` v1.1.0→1.1.1——`_DECISION_POINTS` 补 `"D7_DREAM_FILTER"`（对齐 `interface_stub/decision_core.pyi:66` 与实现 `server/core/decision/decision_core.py:120`）。
- **测试适配**：`tests/test_tools/e2e/test_decision_e2e.py`——`test_write_with_decision_accept` docstring 中的过期契约依据（`WriteWithDecisionResult(...)`）同步为 pyi @1.1.0 的 Dict 形状描述；该测试代码本已按 `write_result.get("memory_id"/"rejected_id")` dict 方式断言，无逻辑改动。

### 变更原因

- 第十三轮质量评估 G2 批次：2 份 schema 文件物理截断属阻塞性缺陷（json.load 必失败，第十二轮全量校验漏检项）；memory.schema source 枚举与实现缺省值冲突（合法写入数据会被 schema 拒绝）；pre_generated_mock 面与 pyi @1.1.0 漂移（第十二轮 CHANGELOG [1.9.0] 已登记"待后续批次处理"，即本批次）。经实现证据逐条核验后，获人类显式授权修订（授权范围：5 份契约/Mock 文件 + 本 CHANGELOG + 测试 docstring 同步）。

### 影响范围

- memory.schema source 枚举扩展为纯新增（MINOR）：既有 `user`/`vision` 取值校验不受影响，此前会被拒绝的 `radix_decision` 缺省写入转为可校验通过。
- 2 份截断 schema 修复不改变任何既有语义字段，仅使文件恢复可解析；下游按契约加载这 2 份 schema 的校验路径由此恢复可用。
- mock_memory_manager_v2 返回形状变更影响所有直接消费该 Mock 返回值的调用方：旧 `WriteWithDecisionResult` 对象属性访问（`.stored/.reason`）需改为 dict 访问；全仓检索确认无代码引用该 Mock（仅本文件自包含定义与 E2E 测试 docstring），故无适配负担。
- mock_decision_core 补 D7_DREAM_FILTER 为纯新增枚举项，`_write_audit_log` 校验放行该决策点，不影响既有 6 决策点行为。

### 闭合判据

- [x] 5 份授权文件实体修订 + 本 CHANGELOG 记录 + 测试 docstring 同步
- [x] `public/schema/` 全部 45 个 schema 文件 json.load 全量复验 0 失败（含本次修复的 2 份与 memory.schema 枚举扩展）
- [x] mock_memory_manager_v2 三分支返回形状内存自测通过（memories/permanent_memories/rejected）；py_compile 通过
- [x] 契约相关测试（decision/memory/distillation 定向）结果记录于任务报告

## [1.9.0] - 2026-08-30

### 变更内容

- **数据契约变更（MINOR）**：`schema/cluster_backup_unit.schema.json`——`unit` 枚举追加 `"ref_audio"`（8 单元补齐最后缺口），description 补充 ref_audio 语义。对齐 `server/ref_audio_store.py:864/926/995` 的 `_emit("ref_audio", ...)` 事件发射（ref_audio 资产注册/删除事件走集群同步）。
- **数据契约变更（MINOR）**：`schema/storage_decision.schema.json`——`decision_point` 枚举追加 `"D7_DREAM_FILTER"`，description 补充 D7=梦境过滤器确定性拦截语义。对齐 `server/core/decision/decision_core.py:120` DECISION_POINTS 登记（实现 `server/autonomy/dream/filter.py`；`interface_stub/decision_core.pyi:66` 已登记）。另修复该文件原有语法缺陷：`definitions.exceptions` 与根对象缺少 3 个闭合括号（修订前该 schema 无法被 json 解析加载，属阻塞性缺陷；未改动任何语义字段）。
- **数据契约变更（MINOR）**：`schema/emotion_instruction.schema.json`——properties 追加 `speed`（number，0.5~2.0，默认 1.0，真实语速倍率）与 `volume`（number，0.1~2.0，默认 1.0，音量倍率）。对齐 `server/services/emotion_instruction_service.py:117-128` EmotionInstruction dataclass 字段定义（`interface_stub/emotion_instruction_service.pyi` v1.1.0 已含同名字段）。
- **接口契约变更（MINOR）**：`interface_stub/memory_manager_v2.pyi` v1.0.1→1.1.0——`write_with_decision` 签名对齐实现：`(content: str, decision: Any, metadata: Optional[Dict[str, Any]] = None, source: Optional[str] = None) -> Dict[str, Any]`，docstring 写明返回 Dict 含 `location/memory_id/rejected_id` 三键；移除因此无引用的 `WriteWithDecisionResult` 模型（预生成 Mock 为自包含定义，不受影响）。对齐 `server/core/memory/mixins/decision_mixin.py:102-176`；调用方证据 `server/core/vision/narrative_memory.py:209-215`（4 参调用 + dict 访问 `result.get("memory_id")`）。
- **接口契约变更（MINOR）**：`interface_stub/agents.pyi` v1.0.0→1.1.0——补齐实现有而存根缺的 7 处：`GET /agents/default`（agents.py:296-300）、`POST /agents/{agent_id}/default`（agents.py:560-561）、`DELETE /agents/{agent_id}/context`（agents.py:714-715）、`GET/PUT/DELETE /agents/{agent_id}/ref-audio`（agents.py:767-768/780-781/810-811）；`agent_context` 补 `limit: int = 20` 参数（agents.py:675）；新增 `SetAgentRefAudioRequest` 模型（agents.py:213-217：asset_id min_length=1、tts_voice 可选）。
- **接口契约变更（MINOR）**：`interface_stub/chat.pyi` v1.0.0→1.1.0——`POST /chat` 签名改为 `chat(request: Request)` 直收 fastapi.Request、无 Pydantic 体（对齐 chat.py:74-75，multipart/JSON 分流注明）；`GET /chat/history/{session_id}` 补 `limit: int = 50` 参数（对齐 chat.py:372-373）；补 `POST /summary-agent/chat/stream` 端点与 `SummaryAgentChatRequest` 模型（message/agent_id="summary-agent"/images/target_session_id，对齐 chat.py:620-636）。
- **接口契约变更（PATCH）**：`interface_stub/template_engine.pyi` v1.0.0→1.0.1——修正 `@see public/schema/template_registry.schema.json` 悬空引用（该 schema 文件不存在），改为指向实现位置 `server/core/template_engine/template_engine.py`。
- **接口契约变更（MINOR）**：`interface_stub/physio.pyi`——`PhysioSignalStore` 段补 `flush() -> None` 声明（强制落盘、忽略节流间隔）。对齐 `server/autonomy/dream/physio/store.py:102-107`。
- **杂项清理**：删除 `interface_stub/__pycache__/cx_cluster.cpython-314.pyc` 与 `cx_admin.cpython-314.pyc`（interface_stub 仅承载 .pyi 契约存根，对应源 .py 不存在，为历史误生成产物）。

### 变更原因

- 第十二轮质量评估 G2 批次（契约对齐实现，实现为源真理，不改变任何运行行为）：9 份契约文件与实现存在漂移（枚举缺口、字段缺口、签名漂移、端点缺失、悬空引用、幽灵缓存产物），经实现证据逐条核验后，获人类显式授权修订（授权范围：8 份契约文件 + 本 CHANGELOG + 2 个 .pyc 删除）。

### 影响范围

- 三处 schema 枚举/字段追加均为纯新增（MINOR）：已有枚举值与字段未改动，既有合法数据校验不受影响；新增枚举值使此前被 schema 拒绝的合法实现数据（ref_audio 单元、D7 决策点、speed/volume 字段）转为可校验通过。
- memory_manager_v2.pyi 签名修正与实现一致，调用方（narrative_memory.py）已按 4 参 dict 风格调用，无适配需求；WriteWithDecisionResult 在 pyi 中零引用后移除，预生成 Mock 自包含定义不受影响。
- agents.pyi/chat.pyi 端点补齐为纯新增声明（种子存根扩面），不改变任何实现行为；template_engine.pyi 仅注释级修正；physio.pyi 补声明对应实现既有方法。
- 下游登记（未改动）：`public/pre_generated_mock/mock_memory_manager_v2.py` 的 `write_with_decision` 仍返回 `WriteWithDecisionResult` 对象（与真实实现返回 Dict 存在形状差异），属 Mock 面漂移，本次授权清单未含该文件，待后续批次处理。

### 闭合判据

- [x] 8 份契约实体修订（3 schema + 5 pyi）+ CHANGELOG 记录（本条目）+ 2 个 .pyc 删除
- [x] JSON 文件通过 json.tool 语法校验；pyi 通过 ast 语法校验
- [x] 契约相关测试运行（test_orchestrator_stub/test_ref_audio_store 等）结果记录于任务报告

## [1.8.0] - 2026-08-29

### 变更内容

- **接口契约变更（MAJOR）**：`interface_stub/speech_orchestrator.pyi` v2.0.0 整份重写——原 `SpeechOrchestrator` 全库无实现（幽灵契约），删除并以 `server/services/tts_service.py` 的 `TTSService` 实际公开面重建契约（synthesize/synthesize_stream/synthesize_stream_fine/synthesize_with_emotions/synthesize_stream_with_emotions/split_text_streaming/get_voices/health_check/initialize/shutdown + `TTSServiceUnavailableError`；打断职能在语音管线会话层，非编排面）。配套：`tests/test_contracts_qwen3_tts.py::test_orchestrator_stub` 断言随改，全绿。
- **接口契约变更（MINOR）**：`interface_stub/ref_audio_store.pyi` v1.1.0 补齐 per-agent 绑定/快照/集群 emit hook 整层 13 个签名（set_for_agent/get_for_agent/clear_for_agent/list_bindings/asset_used_by_any_agent/set_emit_hook/build_snapshot/restore_snapshot/build_bindings/set_prompt_generator/get_audio_path + `AssetBoundError`/`GeneratedAudio`），`register_from_prompt` 补 async 标注。纯新增，不阻断既有下游。
- **接口契约变更（MAJOR）**：`interface_stub/multimodal_pipeline.pyi` v2.0.0 删除 3 个幽灵方法 `_ocr_worker/_vision_worker/_merge_ocr_vision`（实现中已内联下沉至 `workers.ImageWorker`），补 `__init__` 公开签名。无调用方可依赖（方法不存在于实现），等效无破坏。
- **接口契约变更（MINOR）**：`interface_stub/emotion_instruction_service.pyi` v1.1.0——`EmotionInstruction` 补 `raw/speed/volume` 字段，`generate_instruction` 补 async，新增 `strip_instruction/set_instruction_generator/get_supported_legacy_markers/validate_explicit_instruction` 超集函数。纯新增，不阻断。
- **接口契约变更（PATCH）**：`interface_stub/cx_cluster.pyi` v1.0.1——`confirm_dead` 补 async、`emit` 返回 `int`、`StateReplicator.sync_status` 返回 `Dict[str, Any]`。签名撒谎修正（实现自始如此），无存量调用方按旧存根调用。
- **接口契约变更（PATCH）**：`interface_stub/cx_admin.pyi` v1.0.1——`AdminBatchExecutor.execute` 补 async 与 `stop_on_error=True` 默认值、`AdminControlPlane.dispatch` 默认参数对齐。同上，不阻断。
- **接口契约变更（PATCH）**：`interface_stub/memory_manager_v2.pyi` v1.0.1——`get_rejected_content` 签名对齐实现（`session_id` 必填、`limit` 默认 50、空 session_id 抛 `KeyError`）。按字面属必填性反转（MAJOR），因实现自始必填、零存量调用方依赖旧可选形态，参照 v1.7.0 先例降级 PATCH 记账；配套 `pre_generated_mock/mock_memory_manager_v2.py` v1.2.0 签名同步。
- **配置契约变更（MINOR）**：`config_template/cluster_config.schema.json` 的 `sync_units` 补齐 `ref_audio` 备份单元（enum 与 default 同步为 `["memory", "persona", "config", "session", "ref_audio"]`，对齐 `server/config.py` ClusterConfig 默认值与 `server/core/cluster/units.py` UNIT_REGISTRY）。
- **配置契约变更（PATCH）**：`config_template/computer_control_config.schema.json` 三默认值对齐 Electron 插件实现：`host` `"0.0.0.0"`→`"127.0.0.1"`、`port` `18443`→`8443`（对齐 `APP-Frontend/electron/plugins/computerControl/index.ts`）、`backend_url` `https`→`http`（对齐 `electron/main.ts`）；properties 层与顶层 default 两处同步，字段名与 required 集合未变。
- **配置契约变更（MINOR）**：`config_template/radix_config.json` 契约面补齐实现既有字段——`distillation_service` 补 `quality_llm_enabled/quality_llm_model/quality_llm_timeout_seconds`（对齐 DistillationConfig）、`multimodal_pipeline` 补 `vision_base_url/vision_model/vision_timeout_seconds`（对齐 MultimodalPipelineConfig）；新增字段均带默认值，auto_fill 行为不变。
- **接口契约变更（注释级）**：`interface_stub/distillation_service.pyi` 头部补真实路由核对注释（`/api/v1/distillation/*` + 批量切分 5 端点），注明种子阶段契约；签名未动。

### 变更原因

- 第十一轮质量修复 G4 批次（契约对齐实现，实现为源真理）：11 份契约与实现存在漂移（幽灵类/幽灵方法、缺层、签名撒谎、默认值漂移、契约面窄于实现），经 3 路独立交叉验证确认后，获人类显式授权修订。
- G4-A（schema/config 3 文件）与 G4-B（pyi 6 份修订 + mock 同步 + 测试同步）并行执行，定向测试 97 passed + 125 passed 全绿。

### 影响范围

- speech_orchestrator.pyi 与 multimodal_pipeline.pyi 为 MAJOR（幽灵契约修正），但被删声明在全库零实现零调用方，等效无破坏；memory_manager_v2.pyi 必填性反转已按 v1.7.0 先例降级记账。
- computer_control 三默认值修正影响 auto_fill 产物：新装环境 host 收敛为 127.0.0.1、端口 8443、后端 http——与插件实际监听行为一致；已落盘旧配置不受影响。
- 下游登记（未改动，待后续批次）：①`schema/cluster_backup_unit.schema.json` 的 `unit` 枚举缺 `ref_audio`（8 单元缺 1，数据契约侧同类缺口）；②`memory_manager_v2.pyi` 的 `write_with_decision` 存根与 `decision_mixin.py` 实现存在返回类型/参数漂移；③agents.pyi/chat.pyi 尚有真实端点未覆盖（default/ref-audio 绑定端点、summary-agent 流式端点），属 s0201 补全范围。

### 闭合判据

- [x] 11 份契约实体修订并通过 JSON/ast 语法校验
- [x] 定向测试全绿（test_contracts_computer_control + test_config + test_cluster_ref_audio：97 passed；test_contracts_qwen3_tts + test_narrative_memory + test_memory_mixins + test_ref_audio_assets_router：125 passed）
- [x] CHANGELOG v1.8.0 记录本条目（本文件）

## [1.7.0] - 2026-08-27

### 变更内容

- **数据契约变更（MINOR）**：`schema/memory.schema.json` 从空壳占位补全为完整 draft-07 契约（对齐 `async_manager.py` memories 表建表 L40-L91 与 `write_memory` L126-L176 签名）
  - 新增 17 个字段定义：id/content/memory_type(enum)/importance(1-5)/tags/metadata/permanent/emotion_score/workspace_id/agent_id/vector_id/created_at/updated_at/accessed_at/access_count/decay_score/is_deleted
  - required 按 memories 表 NOT NULL 列集划定；tags/metadata/vector_id 为可空列不入 required
  - `definitions.permanent_memory_record` 登记永久记忆表行结构（source=user|vision、verified）
  - 头部加 `@version` 注释（2.0.0），description 声明源真理与前后端字段映射（前端 type ↔ memory_type）
- **数据契约变更（MINOR）**：`schema/agent_config_v2.schema.json` 修正幽灵契约使与现实一致（对齐 `data/agents.json` 种子结构 + `routers/agents.py` AgentConfig 模型 L66-L86）
  - 必填反转收缩：`[agent_id, name, tools_config, decision_rubric, distillation_enabled]` → `[id, name]`
  - 键修正：`agent_id` → `id`（真实落盘键名）；RADIX 扩展段（tools_config/decision_rubric/distillation_enabled/legacy_parser_enabled）降级为可选
  - 新增现实字段：description/system_prompt/model/temperature/max_tokens/use_memory/use_tools/memory_scene/decay_model/vision_enabled/is_default/created_at/updated_at + 读透传字段 ref_audio_asset_id/tts_voice
  - `_dataAlignmentNotes` 登记对齐证据与旧版校验必败原因

### 变更原因

- 第3轮缺陷修复批次H（配置契约与一致性）：两份 schema 此前均为空壳/幽灵状态——memory.schema.json properties 为空对象；agent_config_v2.schema.json 的 required 与真实 agents.json 数据结构不符（任何真实数据按 draft-07 校验必然失败）。
- 已获人类显式授权修改 public/ 下这两份 schema（批次H 授权范围 H3/H4）。

### 影响范围

- **MINOR 兼容**：两份契约此前均无有效历史实例（空壳无法约束任何数据）、无下游校验依赖（tests 目录 grep 无引用），本次为首次实质生效发布，等效于纯新增，不阻断既有下游。
- 若严格按字段级差异口径（键重命名 agent_id→id、必填性反转）可视为 MAJOR；因零存量数据、零下游依赖，采用 MINOR 记账并在本节显式登记差异清单。
- 下游提醒：蒸馏管理 Agent 场景（decision_core 读 rubric）后续实现时按可选段读取；前端 Memory 展示层 type 字段即 memory_type 别名。

### 闭合判据

- [x] 两份契约实体更新并通过 json语法校验（python -m json.tool）
- [x] CHANGELOG 记录 v1.7.0 条目（本文件）
- [ ] STUB_INDEX.md 幽灵路径更正（agent_tools_v2.pyi 行源真理指向已不存在的 CXHMS 快照路径）待主线程终审后落盘

## [1.6.0] - 2026-08-24

### 变更内容

- **接口契约变更（MINOR）**：`interface_stub/cx_admin.pyi` 新增（管理面 CX-A 认证/能力清单/统一控制/批量/注册/集群桥，错误码 ADMIN_*）
- **接口契约变更（MINOR）**：`interface_stub/cx_cluster.pyi` 新增（哨兵集群身份/发现/传输/心跳/复制/接管/仲裁/总控，错误码 CLUSTER_*）
- **数据契约变更（MINOR）**：`schema/` 新增 10 份：`admin_manifest`、`admin_control`、`admin_batch`、`admin_audit`、`cluster_identity`、`cluster_node`、`cluster_heartbeat`、`cluster_backup_unit`、`cluster_transport`、`cluster_event`
- **配置契约变更（MINOR）**：`config_template/admin_config.schema.json`、`config_template/cluster_config.schema.json` 新增（管理面与哨兵集群两段，默认 enabled=false）

### 变更原因

- 《CX-O 改造文档 · 管理面（CX-A）与哨兵集群（多机互备）》落地：为 CX-A 提供自描述/强认证/可编排控制面，并为多机 CX-O 互为哨兵实时备份"灵魂"提供契约。

### 影响范围

- **MINOR 变更**：纯新增（新 schema/pyi/模板），无既有字段删除/类型变更/必填性反转，不阻断既有下游。
- 下游待实现：`server/core/admin/*`、`server/core/cluster/*`、`server/api/routers/cluster.py`、扩展 `router/admin.py`、`server/config.py`（admin/cluster 段）、`server/main.py`（装配）、前端 AdminPage/ClusterPage。

### 闭合判据

- [x] public/schema、public/interface_stub、public/config_template 契约落位
- [x] CHANGELOG v1.6.0 记录本条目
- [ ] 后端实现与前端页面经 spec `admin-plane-sentinel-cluster` 落地并回归

## [1.5.1] - 2026-08-16

### 变更内容

- **配置契约变更（PATCH）**：`config_template/qwen3_tts_config.schema.json` 的 `cosyvoice` 段默认模型名与描述同步 CosyVoice3（CosyVoice2-0.5B → Fun-CosyVoice3-0.5B-2512）
  - `cosyvoice.model` 默认值 `CosyVoice2-0.5B` → `Fun-CosyVoice3-0.5B-2512`
  - `cosyvoice` 段 description 与 `base_url` description 同步 CosyVoice3-0.5B
  - 顶层 description 同步「带参考音频的语音克隆由 CosyVoice2 → CosyVoice3 承接」
- **数据契约变更（PATCH）**：`schema/speech_synthesis_response.schema.json` 的 `runtime` 描述文本同步 cosyvoice（CosyVoice2-0.5B → CosyVoice3-0.5B）
- **数据契约变更（PATCH）**：`schema/qwen3_tts_error_codes.json` 的 `RUNTIME_UNSUPPORTED` message 同步「需 CosyVoice3 克隆运行时」
- **接口契约变更（PATCH）**：`interface_stub/qwen3_tts_provider.pyi` 职责注释同步 cosyvoice（CosyVoice2 → CosyVoice3）

### 变更原因

- 用户裁决将 CosyVoice 主运行时由 CosyVoice2-0.5B 升级为 CosyVoice3-0.5B（Fun-CosyVoice3-0.5B-2512，用户确认 QwenAudio/CosyVoice 来源），TTFT/RTF 更优。
- 通过 AskUserQuestion 显式授权「授权同步」public/ 契约描述与默认值（rules-0 §四-10 + rules-4 §4.3 + s0601）。

### 影响范围

- **PATCH 变更**：仅默认值与描述文本更新，无字段增删/类型变更/枚举变更，不阻断下游。
- 下游已同步：`CX-O-SERVER/server/config.py`（Qwen3TTSCosyVoiceConfig.model=Fun-CosyVoice3-0.5B-2512）、`CX-O-SERVER/config.json`（cosyvoice.model）、`CX-O-SERVER/server/qwen3_tts_provider.py`（DEFAULT_COSYVOICE_MODEL）、`tests/test_qwen3_tts_provider.py`（35 passed）。

### 闭合判据

- [x] 4 份契约实体已按 s0601 流程经人类批准更新（PATCH，无结构变更）
- [x] 代码侧 config/provider/tests 已同步并通过定向回归（35 passed）
- [x] CHANGELOG 记录 v1.5.1 条目（本文件）

## [1.5.0] - 2026-08-16

### 变更内容

- **配置契约变更（MINOR）**：`config_template/qwen3_tts_config.schema.json` 落地 CosyVoice2 主 + Qwen3-TTS Base 降级架构（spec `cosyvoice2-primary-qwen3tts-base-fallback` + s0601 契约变更适配，人类显式批准）
  - 删除 `indextts` 段（IndexTTS-2.5 克隆运行时移除）
  - 新增 `cosyvoice` 段（base_url/model/timeout_seconds/sample_rate，承载带 refs 的语音克隆与情感合成，默认 8094/CosyVoice2-0.5B）
  - 新增 `qwen3_base` 段（base_url/model/timeout_seconds/sample_rate，承载全局降级，默认 8093/Qwen/Qwen3-TTS-12Hz-1.7B-Base）
  - `runtime` 保持 `["vllm"]`（配置层首选，内部映射 voicedesign 运行时）
  - `legacy_engine_removed` 描述移除 cosyvoice 旧引擎语义（cosyvoice 已恢复为一级运行时）
- **数据契约变更（MINOR）**：`schema/speech_synthesis_response.schema.json` 的 `runtime` 枚举 `[vllm, indextts]` → `[voicedesign, cosyvoice, qwen3_base]`
- **接口契约变更（PATCH）**：`interface_stub/qwen3_tts_provider.pyi` 职责注释同步 voicedesign（vLLM VoiceDesign）/ cosyvoice（CosyVoice2）/ qwen3_base（Qwen3-TTS Base），`ProviderHealth.runtime` 注释更新

### 变更原因

- 用户裁决替换 IndexTTS 加速方案：IndexTTS-2.5 三阶段流水线复杂、QwenEmotion 10s 固有瓶颈、torch.compile 编译成本高；改用 CosyVoice2-0.5B 作为带 refs 克隆/情感主运行时（极端优化），VoiceDesign 保留（无 refs 音频设计），Qwen3-TTS Base 作全局降级，移除 IndexTTS。
- 通过 AskUserQuestion 显式授权「批准落位 v1.5.0」public/ 契约（rules-0 §四-10 + rules-4 §4.3 + s0601）。

### 影响范围

- **MINOR 变更**：`runtime` 枚举值变化（vllm/indextts → voicedesign/cosyvoice/qwen3_base）通知依赖模块，不阻断；`indextts` 配置段不再合法，映射移除错误。
- 下游已同步：`CX-O-SERVER/server/config.py`（Qwen3TTSCosyVoiceConfig + Qwen3TTSBaseConfig 替换 Qwen3TTSIndexTTSConfig）、`CX-O-SERVER/config.json`（indextts 段 → cosyvoice + qwen3_base 段）、`CX-O-SERVER/server/qwen3_tts_provider.py`（cosyvoice 主 + qwen3_base 降级路由）、`tests/test_qwen3_tts_provider.py`（35 passed 含降级链测试）。

### 闭合判据

- [x] 3 份契约实体已按 s0601 流程经人类批准更新
- [x] 代码侧 config/provider/tests 已同步并通过定向回归
- [x] CHANGELOG 记录 v1.5.0 条目（本文件）

## [1.4.0] - 2026-08-14

### 变更内容

- **配置契约变更（MINOR）**：`config_template/qwen3_tts_config.schema.json` 落地 VoiceDesign + IndexTTS 双运行时架构（spec `unify-qwen3-tts-migration` + s0601 契约变更适配，人类显式批准）
  - `vllm.model` 默认值 `Qwen/Qwen3-TTS-12Hz-1.7B-CustomVoice` → `Qwen/Qwen3-TTS-12Hz-1.7B-VoiceDesign`
  - `vllm.task_type` 枚举/默认值收紧为 `VoiceDesign`（移除 CustomVoice/Base）
  - `runtime` 枚举收紧为 `["vllm"]`（唯一首选）
  - 删除 `official_runtime` 段（官方 Qwen3 Base 临时兜底，已被 IndexTTS 克隆运行时取代）
  - 新增 `indextts` 段（base_url/model/timeout_seconds/sample_rate，承载带 refs 的语音克隆）
- **数据契约变更（MINOR）**：`schema/speech_synthesis_response.schema.json` 的 `runtime` 枚举 `[vllm, official_qwen3]` → `[vllm, indextts]`
- **数据契约变更（PATCH）**：`schema/speech_synthesis_request.schema.json` 的 `voice` 描述「仅 CustomVoice 任务类型」→「仅 vLLM VoiceDesign 任务类型」
- **接口契约变更（PATCH）**：`interface_stub/qwen3_tts_provider.pyi` 职责注释同步 vllm（VoiceDesign）/ indextts（IndexTTS-2.5）

### 变更原因

- 用户裁决「同时需要情感语音克隆与 VoiceDesign，改用 qwen3tts 的 VoiceDesign + IndexTTS」：无参考音频的日常/情感合成由 vLLM VoiceDesign 承接，带参考音频的语音克隆由 IndexTTS-2.5 承接；CustomVoice/Base 模型及官方运行时临时兜底一并移除。
- 通过 AskUserQuestion 显式授权「批准写入」public/ 契约（rules-0 §四-10 + rules-4 §4.3 + s0601）。

### 影响范围

- **MINOR 变更**：`runtime` 枚举值变化（official_qwen3 → indextts）通知依赖模块，不阻断；`vllm.task_type` 收紧为 VoiceDesign，CustomVoice/Base 配置不再合法。
- 下游已同步：`CX-O-SERVER/server/config.py`（Qwen3TTSVLLMConfig 默认 VoiceDesign + 新增 Qwen3TTSIndexTTSConfig）、`CX-O-SERVER/config.json`、`CX-O-SERVER/server/qwen3_tts_provider.py`（indextts 运行时路由）、`tests/test_qwen3_tts_provider.py`（30 passed）、定向回归 144 passed。

### 闭合判据

- [x] 4 份契约实体已按 s0601 流程经人类批准更新
- [x] `python -m pytest tests/test_contracts_qwen3_tts.py` 通过（配置契约 jsonschema 自校验）
- [x] 代码侧 config/provider/tests 已同步并通过定向回归
- [x] CHANGELOG 记录 v1.4.0 条目（本文件）

## [1.3.0] - 2026-08-13

### 变更内容

- **数据契约新增（MINOR）**：统一 Qwen3 TTS 三层契约正式落位 `public/` 公共契约区（spec `unify-qwen3-tts-migration` Task 1 冻结决策，抽象层冻结，能力矩阵摘自 Qwen3-TTS/vLLM-Omni 官方协议，Task 0 探针验证待补）
  - `schema/speech_synthesis_request.schema.json`：归一合成请求（普通/流式/WS/工作站；text 必填；refs 引用资产 ID 禁止本地路径；输出采样率 const 24000）
  - `schema/speech_synthesis_response.schema.json`：非流式响应（audio base64 + runtime 标识 vllm/official_qwen3）
  - `schema/speech_audio_chunk.schema.json`：流式音频块（恰一个 start/一个 final，顺序稳定）
  - `schema/ref_audio_asset.schema.json`：统一参考音频资产（source=prompt/file 双来源，stable ID + checksum 去重，输入采样率 [8000,48000]）
  - `schema/emotion_instruction.schema.json`：LLM 自然语言情感指令（与 reply_text 分离，失败回退中性，禁止 [emotion:*]/Orpheus XML）
  - `schema/qwen3_tts_error_codes.json`：统一错误码枚举（9 码含 http_status，LEGACY_ENGINE_REMOVED 标记旧引擎移除）
- **接口契约新增（MINOR）**：4 份 .pyi 存根
  - `interface_stub/qwen3_tts_provider.pyi`：统一 Provider（synthesize/synthesize_stream/health_check/close + 9 异常类）
  - `interface_stub/ref_audio_store.pyi`：统一参考音频资产存储（register_from_prompt/register_from_file/resolve/list/delete 等）
  - `interface_stub/emotion_instruction_service.pyi`：LLM 情感指令服务（generate_instruction/convert_legacy_marker，含生成回退 vs 显式校验抛错边界）
  - `interface_stub/speech_orchestrator.pyi`：统一语音编排（synthesize_text/synthesize_stream_text/interrupt/close）
- **配置契约新增（MINOR）**：`config_template/qwen3_tts_config.schema.json`（runtime vllm 首选 + official_qwen3 临时兜底、默认值/范围/auto_fill、旧引擎配置映射 LEGACY_ENGINE_REMOVED）
- **索引与 README 更新（PATCH）**：`STUB_INDEX.md`、`schema/README.md`、`config_template/README.md` 追加对应契约行

### 变更原因

- 用户通过 AskUserQuestion 显式授权「批准落位」——统一 Qwen3 TTS 三层契约从规格目录正式落位为跨角色公共真相源（rules-0 §四-10 + rules-4 §4.3）。GN-004 审查为警示放行（CAUTION-PASS），1 SOFT_BLOCK（§五 一致性自检与正文两处矛盾）+ 6 观察已全部修正并获人类确认接受。
- 需求：放弃 F5-TTS/Orpheus、全面改用 Qwen3 TTS、情感改 LLM 自然语言指令、移除工作站参考音频生成、双来源参考音频（提示词生成 + 外部文件）。

### 影响范围

- **MINOR 新增**：11 份契约文件均为新增，不影响 CX-O 现有契约。
- 下游实现待启动：Task 2（Provider）/ Task 3（资产存储）/ Task 4（情感指令）/ Task 5（语音编排）须严格匹配本契约签名。
- 能力假设：`task_type`/`speed`/VoiceDesign/Base 能力基于官方协议，Task 0 部署探针验证后复核，未验证前不视为已部署证实。

### 闭合判据

- [x] 11 份契约实体落位 `public/` 对应目录（6 schema + 4 interface_stub + 1 config_template）
- [ ] 契约测试（jsonschema 自校验 + .pyi 签名匹配）待 Task 1 后续补测试
- [x] 各 README 与 STUB_INDEX 已同步登记

## [1.2.0] - 2026-08-13

### 变更内容

- **数据契约新增（MINOR）**：电脑控制插件三层契约正式落位 `public/` 公共契约区（spec `add-computer-control-cxfc` 冻结决策，迁移自 `.trae/specs/add-computer-control-cxfc/contracts/`）
  - `schema/computer_control_plugin.schema.json`：插件注册数据契约（插件信息 + 三个工具 屏幕/键盘/运行指令 的请求/响应结构 + 统一错误码字段 + 授权状态）
  - `schema/computer_control_error_codes.json`：电脑控制插件统一错误码枚举（8 个错误码，含 http_status 映射）
  - `interface_stub/computer_control.pyi`：插件服务端/后端调用接口存根（health / list_tools / list_skills / call_tool + 8 异常类）
  - `config_template/computer_control_config.schema.json`：插件配置契约（授权/令牌/TLS/run_command 护栏/自启动/管理员权限/后端地址，含默认值与 auto_fill）
- **接口存根索引更新（PATCH）**：`public/interface_stub/STUB_INDEX.md` 追加 `computer_control.pyi` 登记
- **README 更新（PATCH）**：`public/schema/README.md` 与 `public/config_template/README.md` 追加对应契约清单行

### 变更原因

- 用户通过 AskUserQuestion 显式授权「迁移到 public/ 公共区」——电脑控制三层契约从规格目录正式落位为跨角色公共真相源（rules-0 §四-10 + rules-4 §4.3 + s0601 契约变更适配）。
- 测试入口 `tests/test_contracts_computer_control.py` 与 `errors.ts` 引用同步改为 public/ 路径。

### 影响范围

- **MINOR 新增**：4 份契约文件均为新增，不影响 CX-O 现有契约（chat/agents/memory/websocket/RADIX-Lite 等）。
- 下游已同步：`tests/test_contracts_computer_control.py`（CONTRACTS_DIR → public/）、`APP-Frontend/electron/plugins/computerControl/errors.ts`（注释引用）。
- 原 `.trae/specs/add-computer-control-cxfc/contracts/` 下 4 份旧契约文件已随迁移删除，避免双真相源。

### 闭合判据

- [x] 4 份契约实体落位 `public/` 对应目录（schema / interface_stub / config_template）
- [x] `python -m pytest tests/test_contracts_computer_control.py` 通过（21 passed）
- [x] 旧 `contracts/` 目录文件删除，无残留引用（仅保留「迁移自」溯源注释）
- [x] 各 README 与 STUB_INDEX 已同步登记

## [1.1.0] - 2026-07-18

### 变更内容

- **数据契约新增（MINOR）**：从 CXHMS v1.2.0 迁移 5 份 JSON Schema (draft-07+) + 扩展 1 份
  - `distillation_session.schema.json`：蒸馏会话状态机契约（9 状态 + turns 数组 + final_decision）
    - 修正描述「7 状态机」→「9 状态机」（OBS-3 修复，对齐 CXHMS 源码实际状态枚举）
    - `source_type` 枚举扩展 `video` / `audio`（CX-O 多模态扩展）
  - `distillation_log.schema.json`：决策审计日志契约（6 决策点 D1_LOCATION/D2_METADATA/D3_ASK_USER/D4_REDISTILL/D5_CROSS_VALIDATE/D6_REJECT + llm_reasoning + final_decision）
  - `storage_decision.schema.json`：存储决策契约（3 location 枚举 memories/permanent_memories/rejected + rubric_snapshot + override_decision）
  - `agent_config_v2.schema.json`：管理 Agent 配置契约（tools_config 8 工具 + decision_rubric 4 必填阈值 + 3 可选 + distillation_enabled + legacy_parser_enabled）
    - 注：源真理文件名为 `agent_config_v2.schema.json`（非 spec 中误写的 `agent_tools_v2.schema.json`），与 CXHMS 源码 + `agent_tools_v2.pyi` 的 `@see` 引用保持一致
  - `rejected_content.schema.json`：拒绝内容契约（CX-O 新建，CXHMS 无此文件）
    - 字段：`rejected_id` / `session_id` / `original_content` / `quality_score` / `reject_reason` / `rubric_snapshot` / `created_at` / `expires_at` / `is_purged` / `human_overridden`
    - 用于 D6_REJECT 决策时存储质量评分低于 `rubric.quality_reject_threshold` 的内容，保留 `rubric.rejected_content_retention_days` 天（默认 30 天）
  - `multimodal_artifact.schema.json`：多模态预处理产出契约扩展（**MODIFIED**）
    - type 枚举扩展：`text` / `character_card` / `image` + `video` / `audio`（CX-O 扩展）
    - 新增 `native_decode_used` 字段：标记是否使用 vLLM 原生解码（仅对 video/audio 模态有意义）
    - 错误码新增：`VLLM_NATIVE_UNAVAILABLE` (503) / `VIDEO_DECODE_FAILED` (422) / `AUDIO_DECODE_FAILED` (422)
    - 异常契约 `RuntimeError_500.trigger_methods` 加入 `_vllm_native_worker`
    - 异常契约 `ConnectionError_503.trigger_methods` 加入 `_vllm_native_worker`
- **接口契约新增（MINOR）**：新增 6 份 .pyi 存根
  - `template_engine.pyi`：7 方法（`render_template` + CRUD `create_template`/`get_template`/`update_template`/`delete_template`/`list_templates` + `_parse_frontmatter`）
  - `multimodal_pipeline.pyi`：CX-O 扩展版（5 模态：text/character_card/image/video/audio）
    - 包含 CXHMS 原有方法：`preprocess` / `_text_worker` / `_character_card_worker` / `_image_worker` / `_ocr_worker` / `_vision_worker` / `_merge_ocr_vision`
    - 新增 `_vllm_native_worker`：vLLM 原生视频/音频解码 worker，检测 LLM provider，若为 vllm 走 vLLM API 直接投递，否则降级
  - `distillation_service.pyi`：4 API 端点 + 1 内部方法（`start_distillation` / `advance_distillation` / `finalize_distillation` / `get_session_status` / `_transition_state`）
    - 端口说明更新：原 CXHMS「独立 FastAPI 子服务（端口 8011）」→「CX-O-SERVER 路由（端口 8000），作为主路由注册」
    - 状态机描述修正：「7 状态机」→「9 状态机」
  - `decision_core.pyi`：9 方法（6 决策点 `_decide_location` / `_decide_metadata` / `_decide_ask_user` / `_decide_redistill` / `_decide_cross_validate` / `_decide_reject` + `_load_rubric` + `_llm_decide` + `_write_audit_log`）
  - `memory_manager_v2.pyi`：3 方法（`write_with_decision` + `get_rejected_content` + `cleanup_expired_rejected_content`）
  - `agent_tools_v2.pyi`：8 工具方法（`create_memory_tool` / `search_memory_tool` / `update_memory_tool` / `delete_memory_tool` / `render_template_tool` / `list_templates_tool` / `preprocess_multimodal_tool` / `distill_content_tool`）
- **配置契约新增（MINOR）**：新增 `radix_config.json`（CX-O 适配版，5 段）
  - `distillation_service`：端口 8001 → 8000（CX-O-SERVER 主路由），main_backend_url 同步更新
  - `multimodal_pipeline`：3 模态 → 5 模态（text/character_card/image/video/audio），新增 `vllm_native_enabled` 字段（默认 true）
  - `template_engine`：模板路径与 CXHMS 一致（`data/templates/presets` / `data/templates/custom`）
  - `decision_core`：6 决策点 rubric 默认值（含 `rejected_content_retention_days` 默认 30）
  - `vllm`：base_url / vision_base_url 端口 8002 → 8080（CX-O docker/llm/）
- **接口存根索引更新（PATCH）**：`public/interface_stub/STUB_INDEX.md` 追加 6 个 RADIX .pyi 文件登记

### 变更原因

- spec `migrate-cxhms-radix-acp-multimodal` 实施：迁移 CXHMS RADIX-Lite v1.2.0（模块 7-10）+ ACP v3.1.0 到 CX-O-SERVER，并加强多模态蒸馏（视频/音频使用 vLLM 原生解码，仅当 LLM provider=vllm 时启用）。
- spec 三件套已通过 GN-004 第二次独立审查，结论为「警示放行」（CAUTION-PASS），3 阻断 + 4 SOFT_BLOCK 全部修复，7 ADDED + 2 MODIFIED + 1 REMOVED Requirements 已收口。
- [V] 双重闸门已闭合：GN-004 警示放行 + 人类批准交付（2026-07-18）。
- public/ 文件已获人类显式授权（rules-0 §四-10 + rules-4 §4.3）：用户通过 AskUserQuestion 显式选择「全部 RADIX-Lite(7-10) + ACP」迁移范围 + 「全部放 CX-O-SERVER/server/」目标位置 + 「删除现有 e2e + 复制 test_tools 模式」测试策略。

### 影响范围

- **MINOR 变更**（新增可选字段、新增 schema、扩展枚举）：通知依赖模块，不阻断。
- 新增的 5 schema + 6 .pyi + 1 config 独立于 CX-O 现有契约（chat/agents/memory/websocket 等），不影响现有模块。
- `multimodal_artifact.schema.json` 的 type 枚举扩展为 **MINOR 兼容**：现有 type=text/character_card/image 的数据仍合法，新增 video/audio 仅在 CX-O 多模态蒸馏场景使用。
- 下游影响：
  - `CX-O-SERVER/server/core/template_engine/`（B1）必须严格匹配 `template_engine.pyi` 7 方法签名
  - `CX-O-SERVER/server/core/multimodal/`（B2）必须实现扩展后的 `multimodal_pipeline.pyi`，含 `_vllm_native_worker`
  - `CX-O-SERVER/server/core/decision/`（B4）必须实现 6 决策点 + `write_with_decision` + `rejected_content` 表
  - `CX-O-SERVER/server/core/distillation/`（B3，串行依赖 B2+B4）必须实现 9 状态机 + 4 API 端点
  - `CX-O-SERVER/server/core/acp/manager.py`（B5）升级到 v3.1.0 per-agent 隔离
  - `CX-O-SERVER/server/config.py`（B6）新增 4 配置节，默认值与本契约一致
  - 模块间通过 try-except fallback 到 Mock（rules-0 §三），不硬依赖真实实现

### 闭合判据

- [x] 5 份新数据契约存在且通过 jsonschema 自校验
- [x] 1 份扩展数据契约（multimodal_artifact）保留原字段 + 新增 video/audio/native_decode_used
- [x] 6 份接口存根存在且仅含签名（零实现）
- [x] 1 份配置契约存在且含默认值（5 段，CX-O 端口适配）
- [x] CHANGELOG 含 v1.1.0 条目（本文件）
- [x] STUB_INDEX.md 追加 6 个新 .pyi 登记
- [ ] 6 份预生成 Mock 存在且签名匹配 .pyi（Task A2 闭合后勾选）
- [ ] 测试套件可自主执行（Task D5 闭合后勾选）
- [x] GN-004 第二次审查警示放行，[V] 双重闸