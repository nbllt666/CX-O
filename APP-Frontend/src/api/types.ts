/**
 * API 公共类型：与 CX-O 后端响应契约对齐。
 * 域专属类型（graph 节点 / voiceworkstation）在各自客户端模块内定义。
 */

export interface Agent {
  id: string;
  name: string;
  description?: string;
  is_default?: boolean;
  model?: string;
  memory_scene?: string;
  voice_memory_fast?: boolean;
  tools?: string[];
  capabilities?: string[];
  system_prompt?: string;
  temperature?: number;
  max_tokens?: number;
  use_memory?: boolean;
  use_tools?: boolean;
  decay_model?: string;
  vision_enabled?: boolean;
  ref_audio_asset_id?: string | null;
  tts_voice?: string | null;
  created_at?: string;
  updated_at?: string;
}

export interface HealthStatus {
  status: string;
  version?: string;
  components?: Record<string, boolean>;
  timestamp?: string;
  database?: { status: string };
  memory?: { status: string };
  vector_store?: { status: string };
}

export interface GraphStats {
  node_count: number;
  edge_count: number;
  graph_enabled: boolean;
  avg_degree?: number;
  graph_density?: number;
  node_types?: string[];
  edge_types?: string[];
  connected?: boolean;
  libraries?: Record<string, { entity_count: number; relation_count: number }>;
  database_path?: string;
  message?: string;
}

export interface AcpStats {
  total_agents: number;
  active_agents: number;
  total_messages: number;
  total_conversations?: number;
  avg_response_time?: number;
}

export interface AcpAgentRow {
  id: string;
  name: string;
  description?: string;
  capabilities?: string[];
  status?: string;
}

/** ACP 消息：与后端 ACPMessageInfo.to_dict() 字段对齐 */
export interface AcpMessage {
  id: string;
  type: string;
  from_agent_id: string;
  from_agent_name: string;
  to_agent_id: string | null;
  to_group_id: string | null;
  content: Record<string, unknown> | string;
  timestamp: string;
  is_read: boolean;
  is_sent: boolean;
  metadata: Record<string, unknown>;
}

export interface ArchiveStats {
  total_memories: number;
  archived_memories: number;
  active_memories: number;
  total_archived?: number;
  merge_count?: number;
  duplicate_count?: number;
  archive_level_counts?: Record<string, number>;
}

export interface ToolStats {
  total_tools: number;
  enabled_tools: number;
  builtin_tools: number;
  custom_tools: number;
  active_tools?: number;
  mcp_tools?: number;
  total_calls?: number;
}

export interface Tool {
  id: string;
  name: string;
  description: string;
  type: 'builtin' | 'custom' | 'mcp' | 'cxfc';
  status: 'active' | 'inactive' | 'error';
  config: Record<string, unknown>;
  icon?: string;
  created_at: string;
  last_used?: string;
  use_count: number;
  parameters?: Record<string, unknown>;
  examples?: string[];
  tags?: string[];
  source_plugin_id?: string;
}

export interface CxfcPlugin {
  plugin_id: string;
  host?: string;
  port?: number;
  name?: string;
  version?: string;
  capabilities: string[];
  status: 'connected' | 'disconnected';
  transport?: 'direct' | 'relay' | 'embedded';
  last_seen?: string | null;
  tools: Array<{ name: string; description?: string }>;
  skills: Array<{ name: string; description?: string }>;
  created_at?: string | null;
  updated_at?: string | null;
}

export interface CxfcSkill {
  name: string;
  description?: string;
  prompt_template?: string;
  trigger_keywords: string[];
  trigger_events: string[];
  auto_inject: boolean;
  source_plugin_id: string;
}

export interface CxfcDiscoveredPlugin {
  host: string;
  port: number;
  name?: string;
  capabilities: string[];
  version?: string;
}

export interface FrontendLimits {
  max_upload_size_mb: number;
  max_chat_images: number;
  avatar_min_width: number;
  avatar_max_width: number;
  temperature_max: number;
  speed_max: number;
}

export interface GraphEntity {
  id: string;
  type: string;
  name?: string;
  properties?: Record<string, unknown>;
  created_at?: string;
}

export interface VectorData {
  memory_id: number;
  content: string;
  memory_type: string;
  importance: number;
  created_at: string;
  has_vector: boolean;
}

export interface DuplicateGroup {
  group_id: string;
  memory_ids: number[];
  canonical_id: number;
  similarity_matrix: Record<string, number>;
}

export interface ArchiveResult {
  archived_count: number;
  merged_count: number;
  errors?: string[];
  results?: {
    archived?: unknown[];
    merged?: unknown[];
  };
}

export interface Memory {
  id: number;
  content: string;
  type: string;
  importance: number;
  tags: string[];
  created_at: string;
  is_archived: boolean;
  archived_at?: string;
  emotion_score?: number;
  /** 来源标记（后端 memories 表列级字段；视觉叙事记忆为 'vision'，普通记忆为 'user'） */
  source?: string;
  metadata?: Record<string, unknown>;
}

export interface Session {
  id: string;
  title: string;
  agent_id: string;
  created_at: string;
  updated_at: string;
  message_count?: number;
  session_id?: string;
}

export interface ChatMessage {
  id: string;
  role: string;
  content: string;
  created_at: string;
}

export interface AvatarInfo {
  id: string;
  name: string;
  type: string;
  size: number;
  created_at: string;
  updated_at?: string;
  metadata?: Record<string, unknown>;
}

/** CX-O-Autonomy 四维动机（0-1，对齐 autonomy_state.schema.json / Motivations） */
export interface AutonomyMotivations {
  curiosity: number;
  social_need: number;
  creative_drive: number;
  fatigue: number;
}

/** 自主系统状态快照（对齐 autonomy_state.schema.json） */
export type AutonomyStatus = AutonomyStatusDisabled | AutonomyStatusActive;

/** 未启用/未装配：后端返回 {"status": "disabled"}（HTTP 200，不抛错） */
export interface AutonomyStatusDisabled {
  status: 'disabled';
}

/** 焦点对象：curiosity 的指向性维度（对齐 autonomy_state.schema.json 的 focus）
 *
 * topic 为"当前最想探索的具体事物"（空串＝暂无明确焦点），level 为对该对象的兴趣强度 0-1。
 */
export interface AutonomyFocus {
  topic: string;
  level: number;
}

/** 已启用：含动机/状态/上次行动等字段；status 对齐精简后的 autonomy_state.schema.json（仅 running/paused/sleeping）
 *
 * 2026-09-27 人类裁决：`daily_budget_used_tokens` / `budget_reset_date` 已随
 * 「删除预算记账闸门」从契约与响应中移除（纯本地项目不需要预算管控）。
 * `focus` 为 2026-09-30 契约 [1.15.0] 新增字段（curiosity 的指向性维度）。
 */
export interface AutonomyStatusActive {
  status: 'running' | 'paused' | 'sleeping';
  motivations?: AutonomyMotivations;
  focus?: AutonomyFocus;
  last_action?: string | null;
  last_cycle_at?: string | null;
  diary_last_at?: string | null;
}

/** 控制指令响应（POST /api/autonomy/control） */
export interface AutonomyControlResult {
  status: string;
  state: {
    enabled: boolean;
    running: boolean;
    status: string;
  };
}

/** 审计日志条目（对齐 autonomy_audit.schema.json） */
export interface AutonomyAuditEntry {
  timestamp: string;
  action: string;
  target?: string;
  payload?: Record<string, unknown>;
  result?: 'success' | 'failed' | 'blocked' | 'skipped';
  error?: string | null;
  cost_tokens?: number;
  trigger_reason?: string;
  expected_outcome?: string;
  motivations?: AutonomyMotivations;
  [key: string]: unknown;
}

/** 自主系统配置（对齐 autonomy_config.schema.json / config.py AutonomyConfig） */
export interface AutonomyConfig {
  enabled: boolean;
  auto_start: boolean;
  agent_id: string;
  loop_interval_minutes: number;
  rss_sources: string[];
  search: {
    mcp_server_name: string;
    fallback_rss: boolean;
  };
  schedule: {
    wake_time: string;
    sleep_time: string;
    golden_start: string;
    golden_end: string;
    diary_time: string;
    quiet_windows: string[];
  };
  platforms: string[];
  permissions: {
    allowed_actions: string[];
    blocked_actions: string[];
  };
  safety: {
    content_gate_enabled: boolean;
    persona_check_enabled: boolean;
    post_rate_per_hour: number;
    user_online_sleep: boolean;
    leave_mode_authorize: boolean;
  };
  store_path: string;
}

// ── T13a 动机/情绪界面与隐私（对齐 contracts/design/t13_ui_privacy.md §6.4） ──

/** 生效档位四值（与 motivation_v2_config.schema.json 的 mode 同域） */
export type AffectMode = 'off' | 'observe' | 'shadow' | 'enabled';

/** 求交原因（与 effectiveMode.cause 逐字一致） */
export type AffectModeCause = 'enabled_false' | 'auto_start_false' | 'mode_off' | 'ok';

/** 实际出站三态：true=已生效 / false=未发出 / null=当前不可判定（禁止把 null 当 false） */
export type AffectEgressState = boolean | null;

/** 四个生成影响开关的实际出站状态 */
export interface AffectEgress {
  prompt_context: AffectEgressState;
  tts: AffectEgressState;
  steer: AffectEgressState;
  visual_influence: AffectEgressState;
}

/** 单项 need（motivation_v2.schema.json#/definitions/need） */
export interface AffectNeed {
  need_id: string;
  value: number;
  confidence: number;
  source: string;
  updated_at: string;
}

/** 情绪 episode（motivation_v2.schema.json#/definitions/episode + evidence_count 投影） */
export interface AffectEpisode {
  episode_id: string;
  cxo_agent_id?: string;
  state_version?: number;
  started_at: string;
  valence: number;
  arousal: number;
  control: number;
  certainty: number;
  confidence: number;
  status: 'active' | 'decaying' | 'ended';
  need_ids?: string[];
  ended_at?: string | null;
  evidence_refs?: Array<Record<string, unknown>>;
  evidence_count?: number;
}

/** 判定来源与概率（appraisalCreatedPayload 投影） */
export interface AffectAppraisal {
  source: string;
  degraded: boolean;
  reason?: string | null;
  probabilities?: Record<string, number> | null;
  probabilities_source?: string | null;
  confidence?: number | null;
  question_id?: string | null;
  model_revision?: string | null;
  head_version?: string | null;
  prompt_version?: string | null;
  calibration_version?: string | null;
  episode_id?: string | null;
}

/** 视觉状态词表（B8 徽章文案固定使用该词表） */
export type AffectVisualStatus =
  | 'observed'
  | 'missing'
  | 'unknown'
  | 'uncalibrated'
  | 'calibrated';

/** 视觉模式卡投影（不采信入站自称 calibration_passed） */
export interface AffectVisual {
  visual_status: AffectVisualStatus;
  calibration_passed: boolean;
  calibration_source?: string | null;
  calibration_registry_version?: string | null;
  evaluation_set_version?: string | null;
  expires_at?: string | null;
  expired?: boolean;
  visual_single_weight?: number | null;
  visual_total_weight?: number | null;
  has_evidence?: boolean;
}

/** steer ack（cx_serve/affect.py 线路形态的投影） */
export interface AffectAck {
  intent_id?: string | null;
  intent_version?: number | null;
  state_version?: number | null;
  applied: boolean;
  units: number;
  degraded: boolean;
  degraded_reason?: string | null;
  t4_ms?: number | null;
  t5_ms?: number | null;
  stream_started?: boolean | null;
}

/** A1 状态投影（GET /api/autonomy/affect/status） */
export interface AffectStatus {
  state_version: number;
  motivations: AutonomyMotivations;
  needs: AffectNeed[];
  focus: AutonomyFocus;
  episode: AffectEpisode | null;
  last_appraisal: AffectAppraisal | null;
  visual: AffectVisual;
  effective_mode: AffectMode;
  configured_mode: AffectMode;
  cause: AffectModeCause;
  forced_off: boolean;
  effective_egress: AffectEgress;
  last_intent?: Record<string, unknown> | null;
  last_ack?: AffectAck | null;
  degraded_reasons: string[];
}

/** A3/A4 设置（不允许写进 autonomy_config.schema.json） */
export interface AffectSettings {
  mode: AffectMode;
  prompt_context_enabled: boolean;
  tts_enabled: boolean;
  steer_enabled: boolean;
  visual_influence_enabled: boolean;
  updated_at?: string | null;
}

/** A2 时间线单项（某段缺失即 null，禁止补默认值） */
export interface AffectTimelineItem {
  intent_id: string | null;
  intent_version?: number | null;
  state_version?: number | null;
  status: string;
  ttl_s?: number | null;
  expires_at?: string | null;
  candidate_execution_hash?: string | null;
  a10?: {
    verdict?: string | null;
    a10_status?: string | null;
    coverage?: { mode?: string | null; spec_count?: number | null } | null;
  } | null;
  ack?: AffectAck | null;
  at?: string | null;
}

/** A2 分页响应 */
export interface AffectTimelinePage {
  items: AffectTimelineItem[];
  total: number;
}

/** A8 单项授权 */
export interface PrivacyConsent {
  consent_key: string;
  granted: boolean;
  updated_at?: string | null;
  revoked_at?: string | null;
}

/** A8 授权列表 */
export interface PrivacyConsents {
  items: PrivacyConsent[];
  version: number;
}

/** A6 手动校准回执（calibration.manual 投影） */
export interface AffectCalibrationResult {
  need_id: string;
  before: number;
  after: number;
  delta: number;
  cooldown_s: number;
  state_version: number;
  event_id: string;
  source: 'manual';
}

/** A7 反馈回执（contract_gap 显式声明契约缺口，不冒充 action.result） */
export interface AffectFeedbackResult {
  recorded: boolean;
  at: string;
  event_id: string;
  contract_gap?: string;
}

/** A5 归零回执 */
export interface AffectResetResult {
  state_version: number;
  invalidated_intents: Array<{ intent_id: string; reason: string }>;
  at: string;
  zero_epoch?: number;
  next_turn_only?: boolean;
}

// ── CX-O DreamTalk 双 LLM 梦境类型（对齐 dreamtalk.schema.json 与 /api/dreamtalk/*） ──

/** 入睡模式：auto 由后端按权重与偏置规则判定，其余为显式模式 */
export type DreamTalkMode = 'auto' | 'memory' | 'wild' | 'dreamless';

/** 实际生效模式（auto 判定后不会保留 auto） */
export type DreamTalkResolvedMode = Exclude<DreamTalkMode, 'auto'>;

/** 会话状态：active=梦境进行中 / ended=已醒来或已判定无梦 */
export type DreamTalkSessionStatus = 'active' | 'ended';

/** 回合说话人：director=潜意识导演 / dreamer=梦者 / awakened=醒者 */
export type DreamTalkSpeaker = 'director' | 'dreamer' | 'awakened';

/** 情绪残留：效价（-1~1）与唤醒度（0~1） */
export interface DreamTalkEmotionResidue {
  valence: number;
  arousal: number;
}

/** 梦境回合（dreamtalk_turn） */
export interface DreamTalkTurn {
  id: string;
  session_id: string;
  seq: number;
  speaker: DreamTalkSpeaker;
  content: string;
  flagged: boolean;
  created_at: string;
}

/** 梦境会话（dreamtalk_session；不含记忆素材内部字段） */
export interface DreamTalkSession {
  id: string;
  agent_id: string;
  created_at: string;
  mode: DreamTalkResolvedMode;
  mode_reason: string;
  status: DreamTalkSessionStatus;
  title: string;
  summary: string;
  emotion_residue: DreamTalkEmotionResidue;
  ended_at: string | null;
  turn_count: number;
}

/** 清醒侧醒来摘要（dreamtalk_recall；不含回合，梦的原文仅在档案中） */
export interface DreamTalkRecall {
  session_id: string;
  created_at: string;
  mode: DreamTalkResolvedMode;
  title: string;
  summary: string;
  emotion_residue: DreamTalkEmotionResidue;
}

/** 会话详情视图：会话 + 可见回合 + 已生成时的醒来摘要 */
export interface DreamTalkSessionView {
  session: DreamTalkSession;
  turns: DreamTalkTurn[];
  recall: DreamTalkRecall | null;
}

/** DreamTalk 配置（16 键，对齐 public/config_template/dreamtalk_config.json） */
export interface DreamTalkConfig {
  enabled: boolean;
  model: string;
  dreamer_model: string;
  director_model: string;
  max_rounds: number;
  context_turns: number;
  mode_weights: string;
  director_temperature: number;
  dreamer_temperature: number;
  wild_director_temperature: number;
  wild_dreamer_temperature: number;
  db_dir: string;
  db_filename: string;
  recall_limit: number;
  summary_title_max_chars: number;
  summary_max_chars: number;
}

/** /api/dreamtalk/health 响应 */
export interface DreamTalkStatus {
  status: string;
  enabled: boolean;
  contract_version: string;
  sessions: number;
}

// ── CX-O-Dream 生理信号（physio）类型（对齐 server/autonomy/dream/physio/ 契约） ──

/** 生理信号状态快照（GET /api/physio/status） */
export type PhysioStatus = PhysioStatusDisabled | PhysioStatusActive;

/** 未启用/未装配：后端返回 {"status": "disabled"}（HTTP 200，不抛错） */
export interface PhysioStatusDisabled {
  status: 'disabled';
}

/** 已启用：含采集器/估计器状态快照 */
export interface PhysioStatusActive {
  status: string;
  enabled: boolean;
  collector: {
    backend: string;
    device_fingerprint?: string | null;
    device_name_hint?: string;
    [key: string]: unknown;
  };
  estimator: {
    base_hr?: number;
    hr_sleep_confidence?: number;
    window_size?: number;
    updated_at?: string | null;
    [key: string]: unknown;
  };
}

/** SleepSensor 融合信号之一（对齐 sleep_sensor 信号结构） */
export interface PhysioSleepSignal {
  name: string;
  label?: string;
  available: boolean;
  weight: number;
  value: number;
}

/** SleepSensor 融合状态（GET /api/physio/sleep）；未启用返回 {"status": "disabled"} */
export type PhysioSleepState =
  | { status: 'disabled' }
  | {
      state: 'AWAKE' | 'DROWSY' | 'ASLEEP' | 'AWAY';
      confidence: number;
      signals: PhysioSleepSignal[];
    };

/** 已配对设备（GET /api/physio/devices；fingerprint 已脱敏展示，id 为真实指纹仅供 forget 使用） */
export interface PhysioDevice {
  /** 设备名（device_name_hint），可能为 null */
  name: string | null;
  /** 脱敏展示指纹（前 8 位 + ****），**不可用于 forget** */
  fingerprint: string;
  /** 真实指纹，仅供 forget 端点使用（脱敏指纹 forget 必 404） */
  id: string;
}

/** 已配对设备列表响应 */
export interface PhysioDevicesResult {
  devices: PhysioDevice[];
}

/** 解除配对结果（POST /api/physio/devices/{fp}/forget） */
export interface PhysioForgetResult {
  status: string;
  fingerprint: string;
}

/** 一键清除基线结果（POST /api/physio/clear） */
export interface PhysioClearResult {
  ok: boolean;
  cleared: boolean;
}

/** physio 配置（对齐 PhysioConfig / dream_physio_config.schema.json） */
export interface PhysioConfig {
  enabled: boolean;
  backend: string;
  device_name_hint: string;
  device_fingerprint: string | null;
  scan_timeout_sec: number;
  reconnect_interval_sec: number;
  base_drop_ratio: number;
  base_drop_confirm_min: number;
  hr_stability_threshold: number;
  base_hr_learning: boolean;
  store_raw_hr: boolean;
}

// ── 弹幕防火墙运营面（对齐 CX-O-SERVER/server/api/routers/firewall.py） ──

/** 防火墙统计快照（GET /api/firewall/stats 的 stats 字段） */
export interface FirewallStats {
  /** 放行总数 */
  allowed: number;
  /** 拦截总数 */
  blocked: number;
  /** 可疑总数（放行但计风险分） */
  suspect: number;
  /** 模型复核超时降级次数 */
  llm_timeout: number;
  /** 注入事件计数 */
  injection_detected: number;
  /** 当前有效黑名单条目数 */
  blocklist_size: number;
  /** 按命中原因分桶 */
  blocked_by_reason?: Record<string, number>;
  /** 按来源通道分桶 */
  blocked_by_source?: Record<string, number>;
  /** 被 ReDoS 护栏拒绝的规则数 */
  patterns_rejected?: number;
  /** 处置留痕落库跳过次数 */
  persist_skipped?: number;
  /** 规则防火墙总开关（服务侧回显） */
  enabled?: boolean;
  /** 已编译规则数 */
  patterns_count?: number;
}

/** 黑名单条目（GET/POST /api/firewall/blocklist 的 items/item） */
export interface FirewallBlockEntry {
  /** 用户标识（拉黑主键） */
  user_id: string;
  /** 拉黑原因 */
  reason: string;
  /** 到期时间戳（秒）；null 表示永久封禁 */
  expires_at: number | null;
  /** 创建时间戳（秒） */
  created_at: number;
}

/** 新增黑名单请求体（POST /api/firewall/blocklist） */
export interface FirewallBlockPayload {
  /** 用户标识（必填，后端 422 校验） */
  user_id: string;
  /** 拉黑原因（可选） */
  reason?: string;
  /** 封禁时长（秒）；null 表示永久封禁 */
  duration_sec?: number | null;
}

/** 处置留痕条目（GET /api/firewall/rejected 的 items） */
export interface FirewallRejectedItem {
  /** 处置时间戳（秒） */
  ts: number;
  /** 来源通道：live / meeting / gate 等 */
  source: string;
  user_id: string;
  username: string;
  /** 原始弹幕原文 */
  content: string;
  /** 命中原因（后端类别键或可读描述） */
  reason: string;
  /** 三档判定：allow / suspect / block */
  decision: string;
  /** 风险分 0-100 */
  risk: number;
  /** 处置动作：pass / drop / withdraw */
  action: string;
  /** 服务端消息标识 */
  msg_id: string;
}

/** 处置留痕分页结果（GET /api/firewall/rejected） */
export interface FirewallRejectedPage {
  items: FirewallRejectedItem[];
  total: number;
}

/** 模型审核模式（services.firewall_v3.interrupt.mode） */
export type FirewallModerationMode = 'main_llm' | 'independent_llm';
