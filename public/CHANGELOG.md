# 契约变更日志

> 本文件记录 `public/` 下三层契约的版本化变更（rules-3 §六）。

## 格式

```
## [版本号] - YYYY-MM-DD

### 变更类型（MAJOR/MINOR/PATCH）
- **变更内容**：具体描述
- **变更原因**：为什么变更
- **影响范围**：受影响的模块/服务
- **变更来源**：s0201/s0601/人工
```

---

## [0.5.0] - 2026-12-26

### 契约遗留项收尾（MINOR，含 1 项 MAJOR 与 2 项 PATCH）
- **变更内容**：
  ① `interface_stub/vision.pyi` → **2.0.0（MAJOR）**：`VisionClipResponse` 由「异步叙事产出契约」校正为「基座端点真实返回」——新增 `accepted`、`pending`、`dropped`，`clip_id` 由必填改可选（`vision_enhanced.enabled=false` 时只返回 `accepted=false`），`narrative` / `ok` 标 `@deprecated`（基座端点不产出，由异步 consumer 消费）；`VisionEventMeta` / `VideoClip` 登记实现侧 Pydantic 宿主（`server/api/routers/vision.py` 同名模型）。
  ② `interface_stub/cxo_tuner.pyi` → **1.2.0（MINOR）**：新增「CX-O 侧代理响应模型」段 8 个信封模型（`ConversationSample` / `ConversationsResponse` / `DatasetStatsResponse` / `FeedbackForwardResponse` / `TrainStatusResponse` / `AdapterListResponse` / `AdapterDeleteResponse` / `JudgeBuildProxyResponse`，与 `server/api/routers/tuner.py` 同名模型 1:1 对应），并给 `ApplyAdapterResponse` 追加代理侧可选字段 `lora_enabled` / `rollback`（上游返回为其字段子集，向后兼容）。
  ③ `interface_stub/dream.pyi` → **1.0.1（PATCH）**：候选生成端点 `POST /api/dream/trigger`、`GET /api/dream/list`、`POST /api/dream/confirm`、`POST /api/dream/reject`、`POST /api/dream/purge` 逐条标 `@deprecated`，注明「自 v1.0.1 起由 dreamtalk 承接，见 `STUB_INDEX.md`『DreamTalk 存根清单』」；类/方法签名零变化，未删除任何声明。
  ④ `config_template/env.schema.json` → **2.0.0（MINOR）**：`properties` 由 **0 → 39**（按 `.env.example` 的 `KEY=VALUE` 以 python-dotenv 风格逐键解析生成，类型按默认值字面量推断，description 取该行上方注释），`required: ["ADMIN_API_KEY"]`，`_seedStage` 翻 false，新增 `_generator` / `_optionalKeys`（11 个注释态受支持变量，不伪造默认值）；3 个敏感变量（`ADMIN_API_KEY` / `WEAVIATE_API_KEY` / `ANYTHINGLLM_API_KEY`）标 `writeOnly` + `sensitive`。
  ⑤ 实现侧同步（非 `public/`）：`server/api/routers/vision.py` 新增 `VisionEventMeta` / `VideoClip` / `VisionClipResponse` / `FilterFrameResponse` 并给 `POST /vision/clip`（`APIResponse[VisionClipResponse]`）与 `POST /vision/frame`（`FilterFrameResponse` + `exclude_unset`）挂 `response_model`；`server/api/routers/tuner.py` 新增 10 个模型并给 9 个 `/api/v1/tuner/*` 端点全部挂 `response_model`。响应字段与现状一致（未新增噪声键）。
- **变更原因**：对账表 `contract_gap_audit.md` 中 12 项「遗留」逐项收敛——其中 A-2/A-3/I-18「响应模型契约无实现」、A-8/I-16「下线端点未标注 @deprecated」、I-09/I-10 残留的 env 空壳均属「契约声明与实现不同源」；`verification_report.md` H1 明确要求「遗留项必须收敛为补齐实现 / 删除声明 / 已知限制三态，不留『未处置』」。
- **影响范围**：`vision.pyi` 为 MAJOR（必填性反转：`clip_id` required → optional）——**影响范围 = 0**：全仓无按旧形状实现的模块、无消费方（种子存根），无下游需适配；其余 3 份为纯新增/注释级变更（无字段删除、无类型变更）。`env.schema.json` 的 `required` 新增 `ADMIN_API_KEY` 与 AGENTS.md §4.10 鉴权基线（`ADMIN_API_KEY` 必填，未配置时记忆/知识库/WS 端点一律 403）一致。`env.schema.json` 自此为**生成物**：新增变量必须先改 `.env.example` 再重新生成，禁止手改 properties。
- **变更来源**：人类已显式授权写 `public/`（**REQ-07**，见变更文档 `.trae/documents/20261226_模块0_契约遗留项收尾.md`）；流程入口 s0601。

### 闭合判据
- [x] 4 份契约文件语法自验：`vision.pyi` / `cxo_tuner.pyi` / `dream.pyi` `ast.parse` 通过；`env.schema.json` `json.load` + `Draft7Validator.check_schema` 通过
- [x] `env.schema.json` 的 `properties` 键集合与 `.env.example` 赋值行逐键一致（39/39）
- [x] 响应模型落地由可执行用例锁定：`CX-O-SERVER/tests/test_api_response_models.py`（15 passed，含 OpenAPI 模型名断言）
- [x] 配置真值/错误码复跑：`CX-O-SERVER/tests/test_service_unavailable_status.py`（17 passed，4 个 503 + 4 个 `effective` + 5 个真值来源）
- [x] 代办留痕：`contract_gap_audit.md` 每行状态改为 `已补齐 / 已删除 / 已知限制（附理由与承接方）`，末尾给出最终统计

---

## [0.4.0] - 2026-12-26

### 契约补齐批次（MINOR，含 PATCH 项）
- **变更内容**：验证报告未通过项（B5/C3c/D4/F6/H1）后端修复配套的契约批次——①`config_template/unified_config.schema.json` **2.0.0**（MINOR）：由 `UnifiedConfig.model_json_schema()` 机器生成，`properties` 0 → 35 顶层节 + 81 `$defs`，`_seedStage` 翻 false 并登记 `_generatedFrom`/`_generatedAt`；同批新增 `ServicesConfig.vad`（运行期写回位）。②`config_template/settings_json.schema.json` **2.0.0**（MINOR）：`services` + `tts` 子集。③`config_template/default_yaml.schema.json` **2.0.0**（MINOR）：顶层节视图（同源生成）。④`config_template/env.schema.json` **1.0.2**（PATCH）：保留 `_seedStage: true` 并补 `_seedStageReason`——env 由 `.env.example` 承载，不属 `UnifiedConfig` 字段子集，不伪造 properties。⑤新增 `interface_stub/graph.pyi` **1.0.0**（MINOR）：29 条 `/api/graph` 端点 + 15 DTO（补齐对账遗留项 I-15）。⑥`interface_stub/firewall.pyi` **1.1.0**（MINOR）：`FirewallV3Config.effective`（`GET /api/firewall/v3/config` 运行期真值）+ `FirewallStats.llm_degraded`。⑦`schema/firewall_decision.schema.json` **1.1.0**（MINOR）：`firewall_stats` 帧 stats 增 `llm_degraded`（「审核降级」态数据源）。
- **变更原因**：`verification_report.md` 判定 F6「审核降级态后端无键，真机不可达」、H1「4 份配置契约空壳 + `graph.pyi` 缺失 + v3 config 无 effective + vad.parallel 未写回」。契约必须与实现同源，否则前端与下游继续读不存在/未钳制的字段。
- **影响范围**：4 份配置契约（3 份生成物 + 1 份说明性 PATCH）+ 2 份存根 + 1 份数据契约；无字段删除/类型变更/必填性反转。三份生成物自此**禁止手改 properties**（先改 `server/config.py` 再重新生成）。`GET /api/firewall/stats` 顶层新增 `degraded`（与 `stats.llm_degraded` 同值），前端两种读法均可用。
- **变更来源**：人类在本轮后端修复任务中显式授权写 `public/`（子任务指令原文列明 H1 改动清单与 CHANGELOG 要求）；契约变更流程入口 s0601。

### 闭合判据
- [x] 4 份 schema `json.load` + `Draft7Validator.check_schema` 通过（unified 35 节 / settings 2 节 / default_yaml 35 节 / env 0 节但 `_seedStageReason` 明示）
- [x] `graph.pyi` 可被 `ast.parse` 解析（29 条端点全覆盖 `server/api/routers/graph.py`）
- [x] 详细记录见 `public/schema/CHANGELOG.md` [1.22.0] 同日条目

---

## [0.3.0] - 2026-12-26

### 契约补齐批次（MINOR）
- **变更内容**：spec `harden-danmaku-firewall-honeybadger` Task 7A 批次——①新增 `interface_stub/firewall.pyi` v1.0.0（7 端点 + 16 DTO，异常契约按 404/422/500 分级；模块 docstring 声明 `GET /api/firewall/config` 的 `llm`/`blocking`/`decision`/`enabled`/`rules` 为 legacy 回显，真值以 `config.effective` 为准）；②新增 `schema/firewall_decision.schema.json` v1.0.0（`moderationDecision` + `danmaku`/`danmaku_removed`/`danmaku_bite`/`firewall_stats` 四帧 payload）；③新增 `schema/firewall_limits.schema.json` v1.0.0（`limits.firewall` 5 键 + `meeting.danmaku_source` 5 键）；④新增 `config_template/firewall_v3.schema.json` v1.0.0（`interrupt`/`bite`/`canary`/`suspect` 四段，默认值与钳制区间逐键取自 `server/services/firewall_v3.py`）；⑤`interface_stub/memory_manager_v2.pyi` → v1.2.0（MINOR）：宿主类名改为实现真实类 `_DecisionMixin`（`server/core/memory/mixins/decision_mixin.py`），保留 `MemoryManagerV2` 为 deprecated 别名；⑥`interface_stub/cxo_motivation_v2.pyi` → v1.1.0（MINOR）：`CxoAffectClient` 改为指向实现真实宿主 `server/autonomy/core/affect/policy.py::AffectPolicy`（deprecated 别名保留）；⑦`interface_stub/websocket.pyi` → v1.1.0（MINOR）：`ExternalEventsActions` 改为镜像实现的 `EventsActions`（`server/protocol/actions.py:135`，`events.subscribe`/`events.unsubscribe`），`external_event` 帧的发出方登记为 `core/websocket/manager.py::broadcast_external_event`（非 action 常量）；⑧`interface_stub/cx_admin.pyi` → v1.2.0（MINOR）：`AdminToken` → `AdminTokenConfig`（`server/config.py:848`，字段 `token`/`level="readonly"`），`AdminToken` 保留为 deprecated 别名并删除实现中不存在的 `name` 字段；⑨`interface_stub/cxo_tuner.pyi` → v1.1.1（PATCH）：`build_judge` 注明新增的 CX-O 代理端点 `POST /api/v1/tuner/judge/build`。
- **变更原因**：对账结论（`contract_gap_audit.md` 表 A-1/A-4/A-5/A-6/A-7、表 B-1/B-2/B-7、表 D-9/D-10）证明契约缺位与类名悬空；实现为源真理，故以代码为准修正存根、补齐缺位契约，不为迁就存根造空类。人类已显式授权写 `public/`（Task 7A.4 [V] 闸门，s0601 入口）。
- **影响范围**：4 份新增契约文件 + 5 份存根修订（4 处类名对齐 + 1 处注释补充）。无既有契约字段删除/类型变更/必填性反转，下游不阻断；存根改名处均保留 deprecated 别名，旧引用不会断。
- **变更来源**：s0601（spec `harden-danmaku-firewall-honeybadger` Task 7A）

### 闭合判据
- [x] 4 份新契约文件 JSON 合法且 `Draft7Validator.check_schema` 通过
- [x] `firewall_v3.schema.json` 默认值/键集合与 `normalize_v3_config({})` 机器比对 `mismatches=[]`
- [x] `firewall_limits.schema.json` 两节默认值与 `FirewallLimitsConfig()` / `DanmakuSourceConfig()` 机器比对零差异
- [x] 三份数据/配置契约的可执行测试套件落盘：`CX-O-SERVER/tests/test_contracts_firewall.py`（29 passed，含合法/非法样例与 `.pyi` ast 解析）
- [x] 5 份存根可被 ast 解析（`python -m pytest tests/ -q --collect-only` 无导入错误）
- [x] 详细记录见 `public/schema/CHANGELOG.md` [1.21.0] 同日条目

---

## [0.2.0] - 2026-08-30

### 契约修复批次（MINOR，含 PATCH 项）
- **变更内容**：第十五轮 G4 契约批次——①`interface_stub/template_engine.pyi` v1.0.2（PATCH）：清理 docstring 残留悬空 schema 引用改指实现位置（连带 `pre_generated_mock/mock_template_engine.py` 5 处注释与 `pre_generated_mock/README.md` 表格行同步）；②`config_template/settings_json.schema.json` 1.0.1（PATCH）：`_sourceOfTruth.primary` 改指实际加载点 `CX-O-SERVER/config/settings.json`，note 补 `adaptive_polling` 子段；③`config_template/default_yaml.schema.json` 1.0.1（PATCH）：指针改指实现 `server/config.py`（UnifiedConfig），加注源已并入、契约待 s0201 重建；④`config_template/radix_config.json` 1.2.0（MINOR）：`decision_core` 补 `rubric_path`/`audit_log_path`、根级补 `legacy_port`（对齐 `server/config.py` 默认值，纯新增带默认值不阻断）；⑤`interface_stub/memory.pyi` 1.1.1（PATCH）：update_memory/delete_memory/rag_search 三处签名对齐实现（修正 str 笔误）；⑥删除零代码引用孤儿副本 `CX-O-SERVER/server/config/settings.json`（删除前 SHA256 与真源一致）。
- **变更原因**：第十五轮质量评估 G4 批次修复，实现为源真理；public/ 修改与孤儿副本删除已获人类显式授权（AskUserQuestion 2026-08-30"四批全修+删除孤儿副本"）。
- **影响范围**：注释/指针级修正与纯新增可选字段，无字段删除/类型变更/必填性反转，不阻断既有下游；memory.pyi 签名修正无运行时影响（实现自始如此）。
- **变更来源**：人工（人类显式授权，AskUserQuestion 2026-08-30）

### 闭合判据
- [x] 7 份契约/Mock/README 实体修订 + 1 份孤儿副本删除（哈希核对通过）+ JSON/ast 语法自验通过
- [x] 详细记录见 `public/schema/CHANGELOG.md` [1.11.0] 同日条目

---

## [0.1.1] - 2026-08-14

### 配置契约描述同步（PATCH）
- **变更内容**：`config_template/env.schema.json` 的 `_sourceOfTruth.note` 与 `config_template/README.md`（Schema 清单行 + 配置体系现状第 4 条）中 F5-TTS/Orpheus TTS 环境变量描述更新为当前真实状态（`.env.example` 现仅含 LLM 推理服务 + CX-O-SERVER 连接变量组）。种子阶段，无字段增删。
- **变更原因**：spec `unify-qwen3-tts-migration` Task 7 已移除 F5-TTS/Orpheus 运行时与配置（`.env.example` 同步删除旧组），但 `public/` 契约描述未随迁移同步，属过期描述。GN-004 交付前审查观察项 ③，走 s0601 契约变更适配流程，人类已显式授权更新（AskUserQuestion 2026-08-14）。
- **影响范围**：仅描述文本（PATCH），无字段/签名/默认值变化，不影响任何下游模块。env.schema.json 仍为种子占位（`_seedStage: true`、`properties` 空），完整 Schema 待 s0201 承接。
- **变更来源**：s0601

### 闭合判据
- [x] env.schema.json 与 README 描述已同步为当前真实状态
- [x] 全仓 grep 确认无旧引擎（F5-TTS/Orpheus）env 变量描述残留（public/ 内）

---

## [Unreleased]

### 初始化
- **版本**：0.1.0（种子阶段）
- **日期**：2026-07-02
- **变更内容**：public/ 三层契约骨架初始化，创建 7 子目录 + 种子文件
- **变更原因**：AC v6 治理层对齐（用户裁决 Option B），建立跨服务公共真相源
- **影响范围**：APP-Frontend / CX-O-SERVER / CX-O-VoiceWorkStation
- **当前状态**：种子文件仅含源真理指针，完整 Schema 待 s0201 承接
- **契约可验证性**：未闭合（测试套件 + rubric 待补）
