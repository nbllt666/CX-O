/**
 * Agent 生活页（P4-T1 + T13a）
 *
 * CX-O-Autonomy 自主系统控制台：
 * - 顶部状态卡片：运行/暂停/休眠/禁用徽章 + 上次行动/上次循环
 * - 四维动机可视化（curiosity/social_need/creative_drive/fatigue 进度条 0-100%）
 *   + **当前焦点**（curiosity 的指向性维度：focus.topic + 兴趣强度，2026-10-02 起展示）
 * - 控制区：未启用时「启用」；已启用时「禁用」（恒显示，总开关可回退）+
 *   running 时「暂停」、paused/sleeping 时「恢复」、自动启动设置（急停入口已移除）；
 *   2026-09-27 人类裁决后「暂停/禁用」为**任务级启停**（后端真正 stop/start 后台
 *   循环任务），前端交互不变
 * - 行为回放：审计列表（timestamp/action/target/result/trigger_reason，加载更多分页）
 *
 * 2026-09-27 人类裁决：日预算用量比例条与成本告警已随「删除预算记账闸门」
 * 一并移除（纯本地项目不需要预算管控）。
 *
 * T13a 新增区块（`contracts/design/t13_ui_privacy.md` §2.1，B5–B12）：
 * - B5 模式与四个生成影响开关（配置模式 × 有效模式求交；实际出站三态徽章）
 * - B6 情绪 episode 卡（无 episode ≠ 中性）
 * - B7 判定概率与证据（缺失即"无概率"，禁止 0% 占位）
 * - B8 视觉模式（missing/uncalibrated 固定文案，不写"中性"）
 * - B9 intent/A10/ack 时间线（某段缺失显示"当前不可判定"）
 * - B10 手动 needs 校准与三档反馈（情绪首版只读）
 * - B11 8 类授权（读失败全部显示"未知"）
 * - B12 删除与跨仓回执（T13b）：创建删除（scope + 目标 ID）、刷新/轮询五态、
 *   两仓计数/失败项/next_retry_at/deletion_epoch；只有 status=deleted 且两仓 ok 且
 *   all_old_refs_unreadable 才显示"已删除"，failed/pending_retry 必须展示失败项与重试时间
 *
 * 数据全部来自 autonomyApi。降级口径：
 * - getStatus 返回 null（后端离线）→ 全页错误态 + 重试
 * - getStatus 返回 {status:"disabled"}（未启用）→ 状态卡「未启用」徽章 + 引导提示
 * - config / audit / affect 各区块**独立容错**，失败不影响主状态展示
 * - 所有请求失败一律"错误态 + 保留上次值"，禁止乐观成功（§4.2 R8）
 */
import { useCallback, useEffect, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import {
  AlertTriangle,
  Ban,
  Brain,
  Eye,
  Gauge,
  HeartPulse,
  Pause,
  Play,
  Power,
  RefreshCw,
  RotateCcw,
  ShieldCheck,
  SlidersHorizontal,
  Sparkles,
  Trash2,
} from 'lucide-react';
import { autonomyApi } from '@/api/clients/autonomy';
import type {
  AutonomyControlAction,
  DeletionAggregate,
  DeletionScope,
  DeletionStatus,
} from '@/api/clients/autonomy';
import type {
  AffectAck,
  AffectAppraisal,
  AffectCalibrationResult,
  AffectEgressState,
  AffectEpisode,
  AffectMode,
  AffectSettings,
  AffectStatus,
  AffectTimelineItem,
  AffectVisual,
  AutonomyAuditEntry,
  AutonomyConfig,
  AutonomyMotivations,
  AutonomyStatus,
  AutonomyStatusActive,
  PrivacyConsents,
} from '@/api/types';
import { cn } from '@/lib/utils';
import { SkeletonList } from '@/components/ui-v2';

const AUDIT_PAGE_SIZE = 20;
const TIMELINE_PAGE_SIZE = 10;

/** B12 轮询间隔：仅在非终态（accepted/propagating/pending_retry）时按此间隔刷新 */
const DELETION_POLL_INTERVAL_MS = 3000;

/** 删除作用域（顺序与后端 DELETION_SCOPES 一致） */
const DELETION_SCOPE_ORDER: DeletionScope[] = ['agent', 'session', 'episode', 'export'];

/** 作用域 → i18n 键 */
const DELETION_SCOPE_LABEL_KEYS: Record<DeletionScope, string> = {
  agent: 'management.autonomy.privacy.deletion.create.scopeAgent',
  session: 'management.autonomy.privacy.deletion.create.scopeSession',
  episode: 'management.autonomy.privacy.deletion.create.scopeEpisode',
  export: 'management.autonomy.privacy.deletion.create.scopeExport',
};

const MOTIVATION_KEYS: Array<keyof AutonomyMotivations> = [
  'curiosity',
  'social_need',
  'creative_drive',
  'fatigue',
];

/** 动机条配色（fatigue 用警示色，其余用氛围色） */
const MOTIVATION_TONES: Record<keyof AutonomyMotivations, string> = {
  curiosity: 'bg-sky-400',
  social_need: 'bg-pink-400',
  creative_drive: 'bg-violet-400',
  fatigue: 'bg-amber-400',
};

const EMPTY_MOTIVATIONS: AutonomyMotivations = {
  curiosity: 0,
  social_need: 0,
  creative_drive: 0,
  fatigue: 0,
};

/** T13a 新增 4 项 needs（与旧四维同形态，语义见 needs_catalog.md） */
const EXTRA_NEED_KEYS = ['belonging', 'competence', 'autonomy', 'safety'] as const;

const EXTRA_NEED_TONES: Record<(typeof EXTRA_NEED_KEYS)[number], string> = {
  belonging: 'bg-teal-400',
  competence: 'bg-indigo-400',
  autonomy: 'bg-lime-400',
  safety: 'bg-slate-400',
};

/** 模式四值（顺序写死，与后端 policy.MODES 一致） */
const MODE_ORDER: AffectMode[] = ['off', 'observe', 'shadow', 'enabled'];

/** 可切换的四个开关字段（不含 updated_at） */
type AffectSwitchField =
  | 'prompt_context_enabled'
  | 'tts_enabled'
  | 'steer_enabled'
  | 'visual_influence_enabled';

/** 出站通道名（与 AffectEgress 的键同域） */
type AffectSwitchChannel = 'prompt_context' | 'tts' | 'steer' | 'visual_influence';

/** 四个开关（顺序与后端 policy.SWITCHES 一致） */
const SWITCH_KEYS: Array<{
  switch: AffectSwitchField;
  label: string;
  testId: AffectSwitchChannel;
}> = [
  { switch: 'prompt_context_enabled', label: 'promptContext', testId: 'prompt_context' },
  { switch: 'tts_enabled', label: 'tts', testId: 'tts' },
  { switch: 'steer_enabled', label: 'steer', testId: 'steer' },
  { switch: 'visual_influence_enabled', label: 'visualInfluence', testId: 'visual_influence' },
];

/** 8 类授权的 i18n 键后缀（consent_key → key） */
const CONSENT_LABEL_KEYS: Record<string, string> = {
  text_observation: 'textObservation',
  asr_observation: 'asrObservation',
  camera_capture: 'cameraCapture',
  screen_capture: 'screenCapture',
  video_capture: 'videoCapture',
  raw_media_retention: 'rawMediaRetention',
  visual_latent_retention: 'visualLatentRetention',
  research_export: 'researchExport',
};

/** need.source → i18n 键后缀 */
const NEED_SOURCE_KEYS: Record<string, string> = {
  v1_time: 'v1Time',
  action_success: 'actionSuccess',
  action_failure: 'actionFailure',
  manual: 'manual',
  appraisal: 'appraisal',
  migration: 'migration',
};

// ── 纯函数（可单测；标签值只允许来自 design §4.1 词表，不得据 mode 猜测） ──

/** 来源标签 id（§4.1 五类 + 补充两类；契约缺位用 unavailable 承载） */
export type SourceTagId =
  | 'rule'
  | 'jev'
  | 'manual'
  | 'independent_llm'
  | 'visual_uncalibrated'
  | 'applied'
  | 'not_injected';

/** 生效判据：applied && units>0 && degraded=false（唯一口径，见 design §4.1） */
export function isApplied(ack: AffectAck | null | undefined): boolean {
  if (!ack) return false;
  if (ack.applied !== true) return false;
  if (typeof ack.units !== 'number' || ack.units <= 0) return false;
  return ack.degraded === false;
}

/** 五类来源标签派生（纯函数，只读契约字段） */
export function deriveSourceTags(
  appraisal: AffectAppraisal | null | undefined,
  visual: AffectVisual | null | undefined,
  ack: AffectAck | null | undefined,
): SourceTagId[] {
  const tags: SourceTagId[] = [];
  const source = appraisal?.source ?? '';
  if (
    source === 'jev' &&
    appraisal?.probabilities_source === 'model' &&
    appraisal?.degraded === false
  ) {
    tags.push('jev');
  }
  if (source === 'rule' || source === 'deterministic_fallback') tags.push('rule');
  if (source === 'manual') tags.push('manual');
  // 现契约无 independent_llm 枚举位（§8-U4）→ 固定显示"契约待补"，不借用相邻标签
  tags.push('independent_llm');
  if (
    !visual ||
    visual.calibration_passed !== true ||
    visual.visual_status === 'missing' ||
    visual.visual_status === 'unknown' ||
    visual.visual_status === 'uncalibrated'
  ) {
    tags.push('visual_uncalibrated');
  }
  if (isApplied(ack)) tags.push('applied');
  else if (ack) tags.push('not_injected');
  return tags;
}

/** 概率格式化：缺失返回 null（禁止 0% / 50% 占位，R2） */
export function formatProbability(value: number | null | undefined): string | null {
  if (typeof value !== 'number' || Number.isNaN(value)) return null;
  return `${(value * 100).toFixed(1)}%`;
}

/** 实际出站三态 → 文案键（null 必须落到 unknown，不得落到"未发出"，R5） */
export function egressLabelKey(state: AffectEgressState | undefined): 'applied' | 'notSent' | 'unknown' {
  if (state === true) return 'applied';
  if (state === false) return 'notSent';
  return 'unknown';
}

/** 删除状态 → 文案键（只有 deleted 允许"已删除"，R7） */
export function deletionStateCopy(
  status: 'accepted' | 'propagating' | 'deleted' | 'failed' | 'pending_retry',
): string {
  const map = {
    accepted: 'accepted',
    propagating: 'propagating',
    deleted: 'deleted',
    failed: 'failed',
    pending_retry: 'pendingRetry',
  } as const;
  return map[status];
}

/** 展示态：五态 + indeterminate（回执与"已删除"判据冲突 / 缺失 / 未知状态） */
export type DeletionDisplayStatus = DeletionStatus | 'indeterminate';

/** 失败项合并（含 CX-S 侧失败；去重后供 UI 逐条展示） */
export function deletionFailures(
  aggregate: DeletionAggregate | null | undefined,
): string[] {
  if (!aggregate) return [];
  const merged = [...(aggregate.failures ?? []), ...(aggregate.cx_s?.failures ?? [])];
  return Array.from(new Set(merged.filter((item) => typeof item === 'string' && item.length > 0)));
}

/**
 * 是否真正删除完成（design §5.3 唯一口径）：
 * `status=deleted` **且** 两仓 delete_ok **且** 旧 ref 全部不可读 **且** 无失败项。
 * 单侧成功、`failures` 非空、`all_old_refs_unreadable=false` 一律不算。
 */
export function deletionConfirmedDeleted(
  aggregate: DeletionAggregate | null | undefined,
): boolean {
  if (!aggregate) return false;
  if (aggregate.status !== 'deleted') return false;
  if (aggregate.cxo?.delete_ok !== true) return false;
  if (aggregate.cx_s?.delete_ok !== true) return false;
  if (aggregate.all_old_refs_unreadable !== true) return false;
  return deletionFailures(aggregate).length === 0;
}

/**
 * 回执 → 展示态。`deleted` 但判据不满足时降级为 `indeterminate`
 * （不得显示"已删除"，也不得自行改判为 failed）。
 */
export function deletionDisplayStatus(
  aggregate: DeletionAggregate | null | undefined,
): DeletionDisplayStatus {
  if (!aggregate) return 'indeterminate';
  switch (aggregate.status) {
    case 'accepted':
    case 'propagating':
    case 'failed':
    case 'pending_retry':
      return aggregate.status;
    case 'deleted':
      return deletionConfirmedDeleted(aggregate) ? 'deleted' : 'indeterminate';
    default:
      return 'indeterminate';
  }
}

/** 是否需要继续轮询（终态 deleted/failed 与不可判定一律停止，避免无意义请求） */
export function deletionShouldPoll(
  aggregate: DeletionAggregate | null | undefined,
): boolean {
  const status = deletionDisplayStatus(aggregate);
  return status === 'accepted' || status === 'propagating' || status === 'pending_retry';
}

/** 调用可空 API：mock 未提供的方法 / 网络异常统一降级为 null（分区错误态） */
async function safeCall<T>(fn: () => Promise<T | null>): Promise<T | null> {
  try {
    return await fn();
  } catch {
    return null;
  }
}

function isActiveStatus(s: AutonomyStatus | null): s is AutonomyStatusActive {
  return !!s && s.status !== 'disabled';
}

/** 动机进度条 */
function Bar({ pct, tone, testId }: { pct: number; tone: string; testId?: string }) {
  const width = Math.max(0, Math.min(100, Math.round(pct * 100)));
  return (
    <div
      data-testid={testId}
      className="h-2 w-full overflow-hidden rounded-full bg-[rgba(255,255,255,0.08)]"
    >
      <div
        className={cn('h-full rounded-full transition-[width] duration-normal', tone)}
        style={{ width: `${width}%` }}
      />
    </div>
  );
}

/** 来源/状态徽章 */
function Tag({
  children,
  tone = 'neutral',
  testId,
}: {
  children: React.ReactNode;
  tone?: 'neutral' | 'primary' | 'positive' | 'warning' | 'danger' | 'dashed';
  testId?: string;
}) {
  const tones: Record<string, string> = {
    neutral: 'bg-[rgba(255,255,255,0.08)] text-muted-foreground',
    primary: 'bg-primary/15 text-primary',
    positive: 'bg-emerald-500/15 text-emerald-400',
    warning: 'bg-amber-500/15 text-amber-400',
    danger: 'bg-red-500/15 text-red-400',
    dashed: 'border border-dashed border-[var(--glass-border)] text-muted-foreground',
  };
  return (
    <span
      data-testid={testId}
      className={cn('rounded px-1.5 py-0.5 text-[10px] font-medium', tones[tone])}
    >
      {children}
    </span>
  );
}

export default function AutonomyPage() {
  const { t } = useTranslation();
  const [status, setStatus] = useState<AutonomyStatus | null>(null);
  const [config, setConfig] = useState<AutonomyConfig | null>(null);
  const [auditItems, setAuditItems] = useState<AutonomyAuditEntry[]>([]);
  const [auditTotal, setAuditTotal] = useState(0);
  const [auditOffset, setAuditOffset] = useState(0);
  const [auditError, setAuditError] = useState(false);
  const [isLoading, setIsLoading] = useState(true);
  const [loadError, setLoadError] = useState(false);
  const [actionError, setActionError] = useState(false);
  const [busyAction, setBusyAction] = useState<AutonomyControlAction | 'auto_start' | null>(null);
  const [isLoadingMore, setIsLoadingMore] = useState(false);

  // ── T13a：B5–B12 独立状态（每块独立容错） ──
  const [affectStatus, setAffectStatus] = useState<AffectStatus | null>(null);
  const [affectError, setAffectError] = useState(false);
  const [settings, setSettings] = useState<AffectSettings | null>(null);
  const [settingsError, setSettingsError] = useState(false);
  const [settingsActionError, setSettingsActionError] = useState(false);
  const [settingsBusy, setSettingsBusy] = useState(false);
  const [timeline, setTimeline] = useState<AffectTimelineItem[]>([]);
  const [timelineTotal, setTimelineTotal] = useState(0);
  const [timelineOffset, setTimelineOffset] = useState(0);
  const [timelineError, setTimelineError] = useState(false);
  const [timelineLoadingMore, setTimelineLoadingMore] = useState(false);
  const [consents, setConsents] = useState<PrivacyConsents | null>(null);
  const [consentError, setConsentError] = useState(false);
  const [consentBusy, setConsentBusy] = useState<string | null>(null);
  const [consentRevokedAt, setConsentRevokedAt] = useState<Record<string, string>>({});
  const [resetArmed, setResetArmed] = useState(false);
  const [resetBusy, setResetBusy] = useState(false);
  const [resetError, setResetError] = useState(false);
  const [resetNotice, setResetNotice] = useState<{ at: string; version: number } | null>(null);
  const [calibrationNeed, setCalibrationNeed] = useState<string>('curiosity');
  const [calibrationDelta, setCalibrationDelta] = useState<string>('0.1');
  const [calibrationConfirmed, setCalibrationConfirmed] = useState(false);
  const [calibrationBusy, setCalibrationBusy] = useState(false);
  const [calibrationError, setCalibrationError] = useState(false);
  const [calibrationResult, setCalibrationResult] = useState<AffectCalibrationResult | null>(null);
  const [feedbackBusy, setFeedbackBusy] = useState<string | null>(null);
  const [feedbackRecordedAt, setFeedbackRecordedAt] = useState<string | null>(null);
  const [feedbackError, setFeedbackError] = useState(false);

  // ── T13b：B12 删除与跨仓回执 ──
  const [deletionScope, setDeletionScope] = useState<DeletionScope>('agent');
  const [deletionTargetId, setDeletionTargetId] = useState('');
  const [deletionAgentId, setDeletionAgentId] = useState('');
  const [deletionIncludeHistory, setDeletionIncludeHistory] = useState(false);
  const [deletion, setDeletion] = useState<DeletionAggregate | null>(null);
  const [deletionBusy, setDeletionBusy] = useState(false);
  const [deletionRefreshing, setDeletionRefreshing] = useState(false);
  const [deletionError, setDeletionError] = useState<'invalid' | 'create' | 'refresh' | null>(null);
  const deletionPollInFlight = useRef(false);

  const active = isActiveStatus(status);

  const fetchStatusAndConfig = useCallback(async () => {
    const [statusData, configData] = await Promise.all([
      autonomyApi.getStatus(),
      autonomyApi.getConfig().catch(() => null),
    ]);
    setStatus(statusData);
    setConfig(configData);
    return statusData;
  }, []);

  const loadAudit = useCallback(async (nextOffset: number, replace: boolean) => {
    const page = await autonomyApi.getAudit({ limit: AUDIT_PAGE_SIZE, offset: nextOffset });
    if (page === null) {
      setAuditError(true);
      return;
    }
    setAuditError(false);
    setAuditTotal(page.total);
    setAuditOffset(nextOffset + page.items.length);
    setAuditItems((prev) => (replace ? page.items : [...prev, ...page.items]));
  }, []);

  /** 仅刷新 A1 投影（设置/归零/校准后调用，避免整页 loading） */
  const refreshAffectStatus = useCallback(async () => {
    const data = await safeCall(() => autonomyApi.getAffectStatus());
    setAffectError(data === null);
    if (data !== null) setAffectStatus(data);
    return data;
  }, []);

  /** 重新读设置（失败回滚/初始加载共用） */
  const loadSettings = useCallback(async () => {
    const data = await safeCall(() => autonomyApi.getAffectSettings());
    setSettingsError(data === null);
    setSettings(data);
    return data;
  }, []);

  const loadTimeline = useCallback(async (nextOffset: number, replace: boolean) => {
    const page = await safeCall(() =>
      autonomyApi.getAffectTimeline({ limit: TIMELINE_PAGE_SIZE, offset: nextOffset }),
    );
    if (page === null) {
      setTimelineError(true);
      return;
    }
    setTimelineError(false);
    setTimelineTotal(page.total);
    setTimelineOffset(nextOffset + page.items.length);
    setTimeline((prev) => (replace ? page.items : [...prev, ...page.items]));
  }, []);

  const loadConsents = useCallback(async () => {
    const data = await safeCall(() => autonomyApi.getConsents());
    setConsentError(data === null);
    setConsents(data);
    return data;
  }, []);

  const load = useCallback(async () => {
    setIsLoading(true);
    setLoadError(false);
    setActionError(false);
    try {
      const statusData = await fetchStatusAndConfig();
      if (statusData === null) {
        // 后端离线：getStatus 返回 null → 全页错误态
        setLoadError(true);
      }
      await loadAudit(0, true);
      // T13a 各区块并行取数；任一失败只影响自己的区块
      await Promise.all([
        refreshAffectStatus(),
        loadSettings(),
        loadTimeline(0, true),
        loadConsents(),
      ]);
    } catch (error) {
      console.error('Autonomy load failed:', error);
      setLoadError(true);
    } finally {
      setIsLoading(false);
    }
  }, [fetchStatusAndConfig, loadAudit, refreshAffectStatus, loadSettings, loadTimeline, loadConsents]);

  useEffect(() => {
    void load();
  }, [load]);

  const handleControl = async (action: AutonomyControlAction) => {
    if (busyAction) return;
    setBusyAction(action);
    setActionError(false);
    try {
      await autonomyApi.control(action);
      await fetchStatusAndConfig();
      await loadAudit(0, true);
      await refreshAffectStatus();
    } catch (error) {
      console.error('Autonomy control failed:', error);
      setActionError(true);
    } finally {
      setBusyAction(null);
    }
  };

  const handleToggleAutoStart = async () => {
    if (!config || busyAction) return;
    setBusyAction('auto_start');
    setActionError(false);
    try {
      const next = await autonomyApi.updateConfig({ auto_start: !config.auto_start });
      setConfig(next);
      await refreshAffectStatus();
    } catch (error) {
      console.error('Autonomy auto-start update failed:', error);
      setActionError(true);
    } finally {
      setBusyAction(null);
    }
  };

  const handleLoadMore = async () => {
    if (isLoadingMore || auditItems.length >= auditTotal) return;
    setIsLoadingMore(true);
    await loadAudit(auditOffset, false);
    setIsLoadingMore(false);
  };

  const handleLoadMoreTimeline = async () => {
    if (timelineLoadingMore || timeline.length >= timelineTotal) return;
    setTimelineLoadingMore(true);
    await loadTimeline(timelineOffset, false);
    setTimelineLoadingMore(false);
  };

  // ── B5 交互 ──
  const handleModeChange = async (mode: AffectMode) => {
    if (settingsBusy || !settings) return;
    setSettingsBusy(true);
    setSettingsActionError(false);
    try {
      const next = await autonomyApi.updateAffectSettings({ mode });
      setSettings(next);
      await refreshAffectStatus();
    } catch (error) {
      console.error('Affect mode update failed:', error);
      setSettingsActionError(true);
      // 回滚到服务端旧值（不乐观成功）
      await loadSettings();
    } finally {
      setSettingsBusy(false);
    }
  };

  const handleToggleSwitch = async (field: AffectSwitchField) => {
    if (settingsBusy || !settings) return;
    setSettingsBusy(true);
    setSettingsActionError(false);
    try {
      const next = await autonomyApi.updateAffectSettings({ [field]: !settings[field] });
      setSettings(next);
      await refreshAffectStatus();
    } catch (error) {
      console.error('Affect switch update failed:', error);
      setSettingsActionError(true);
      await loadSettings();
    } finally {
      setSettingsBusy(false);
    }
  };

  const handleReset = async () => {
    if (resetBusy) return;
    setResetBusy(true);
    setResetError(false);
    try {
      const result = await autonomyApi.resetAffect();
      setResetNotice({ at: result.at, version: result.state_version });
      setResetArmed(false);
      await refreshAffectStatus();
      await loadTimeline(0, true);
    } catch (error) {
      console.error('Affect reset failed:', error);
      setResetError(true);
      setResetNotice(null);
    } finally {
      setResetBusy(false);
    }
  };

  // ── B10 交互 ──
  const handleCalibration = async () => {
    if (calibrationBusy) return;
    const delta = Number(calibrationDelta);
    if (!Number.isFinite(delta) || delta === 0) {
      setCalibrationError(true);
      setCalibrationResult(null);
      return;
    }
    setCalibrationBusy(true);
    setCalibrationError(false);
    setCalibrationResult(null);
    try {
      const result = await autonomyApi.submitCalibration({
        need_id: calibrationNeed,
        delta,
        confirmed_by_human: calibrationNeed === 'safety' ? calibrationConfirmed : undefined,
      });
      setCalibrationResult(result);
      await refreshAffectStatus();
    } catch (error) {
      console.error('Affect calibration failed:', error);
      setCalibrationError(true);
      await refreshAffectStatus();
    } finally {
      setCalibrationBusy(false);
    }
  };

  const handleFeedback = async (rating: 'appropriate' | 'too_strong' | 'uncomfortable') => {
    const intent = affectStatus?.last_intent as
      | { intent_id?: string; intent_version?: number }
      | null
      | undefined;
    if (!intent?.intent_id || typeof intent.intent_version !== 'number') {
      setFeedbackError(true);
      return;
    }
    setFeedbackBusy(rating);
    setFeedbackError(false);
    try {
      const result = await autonomyApi.submitFeedback({
        rating,
        intent_id: intent.intent_id,
        intent_version: intent.intent_version,
      });
      setFeedbackRecordedAt(result.at);
    } catch (error) {
      console.error('Affect feedback failed:', error);
      setFeedbackError(true);
      setFeedbackRecordedAt(null);
    } finally {
      setFeedbackBusy(null);
    }
  };

  // ── B11 交互 ──
  const handleToggleConsent = async (consentKey: string, granted: boolean) => {
    if (consentBusy) return;
    setConsentBusy(consentKey);
    setConsentError(false);
    try {
      const next = await autonomyApi.updateConsent({
        consent_key: consentKey,
        granted: !granted,
      });
      setConsents((prev) =>
        prev
          ? { ...prev, items: prev.items.map((row) => (row.consent_key === consentKey ? next : row)) }
          : prev,
      );
      if (next.revoked_at) {
        setConsentRevokedAt((prev) => ({ ...prev, [consentKey]: next.revoked_at as string }));
      }
    } catch (error) {
      console.error('Consent update failed:', error);
      setConsentError(true);
      await loadConsents();
    } finally {
      setConsentBusy(null);
    }
  };

  // ── B12 交互（删除与跨仓回执） ──

  /** 回执落盘 + 只有"确认删除完成"时才刷新状态与时间线（失败/等待重试不刷新为成功态） */
  const applyDeletionResult = useCallback(
    async (aggregate: DeletionAggregate) => {
      setDeletion(aggregate);
      if (deletionConfirmedDeleted(aggregate)) {
        await Promise.all([refreshAffectStatus(), loadTimeline(0, true)]);
      }
    },
    [refreshAffectStatus, loadTimeline],
  );

  const deletionId = deletion?.deletion_id ?? null;

  /** 重新读取当前 deletion_id 的进度（手动刷新与轮询共用；失败保留上次回执 + 错误标记） */
  const refreshDeletion = useCallback(
    async (mode: 'manual' | 'poll') => {
      if (!deletionId) return;
      if (mode === 'manual') {
        setDeletionRefreshing(true);
        setDeletionError((prev) => (prev === 'refresh' ? null : prev));
      }
      const data = await safeCall(() => autonomyApi.getDeletion(deletionId));
      if (mode === 'manual') setDeletionRefreshing(false);
      if (data === null) {
        // 404/超时/离线一律只进错误态，不得把旧回执当成功继续展示结论
        if (mode === 'manual') setDeletionError('refresh');
        return;
      }
      await applyDeletionResult(data);
    },
    [deletionId, applyDeletionResult],
  );

  const handleCreateDeletion = async () => {
    if (deletionBusy) return;
    const targetId = deletionTargetId.trim();
    const needsAgentId = deletionScope === 'session' || deletionScope === 'episode';
    const agentId = deletionAgentId.trim();
    if (!targetId || (needsAgentId && !agentId)) {
      setDeletionError('invalid');
      return;
    }
    setDeletionBusy(true);
    setDeletionError(null);
    try {
      const aggregate = await autonomyApi.createDeletion({
        scope: deletionScope,
        target_id: targetId,
        ...(needsAgentId ? { agent_id: agentId } : {}),
        include_history: deletionIncludeHistory,
      });
      await applyDeletionResult(aggregate);
    } catch (error) {
      // 501/超时/4xx/403 一律错误态（不得把"请求失败"显示成已删除）
      console.error('Deletion create failed:', error);
      setDeletionError('create');
    } finally {
      setDeletionBusy(false);
    }
  };

  /** 非终态轮询：只在 accepted/propagating/pending_retry 期间按固定间隔刷新 */
  const deletionPolling = deletionShouldPoll(deletion);
  useEffect(() => {
    if (!deletionPolling) return;
    const timer = setInterval(() => {
      if (deletionPollInFlight.current) return;
      deletionPollInFlight.current = true;
      void refreshDeletion('poll').finally(() => {
        deletionPollInFlight.current = false;
      });
    }, DELETION_POLL_INTERVAL_MS);
    return () => clearInterval(timer);
  }, [deletionPolling, refreshDeletion]);

  const statusMeta = (() => {
    if (!active) {
      return { badgeKey: 'disabled', badgeCls: 'bg-[rgba(255,255,255,0.08)] text-muted-foreground' };
    }
    switch (status.status) {
      case 'running':
        return { badgeKey: 'running', badgeCls: 'bg-emerald-500/15 text-emerald-400' };
      case 'paused':
        return { badgeKey: 'paused', badgeCls: 'bg-amber-500/15 text-amber-400' };
      case 'sleeping':
        return { badgeKey: 'sleeping', badgeCls: 'bg-sky-500/15 text-sky-400' };
      default:
        return { badgeKey: 'disabled', badgeCls: 'bg-[rgba(255,255,255,0.08)] text-muted-foreground' };
    }
  })();

  const motivations = active ? (status.motivations ?? EMPTY_MOTIVATIONS) : EMPTY_MOTIVATIONS;
  // 当前焦点（curiosity 的指向性维度）：空 topic＝暂无明确焦点
  const focusTopic = active ? (status.focus?.topic ?? '') : '';
  const focusLevel = active ? Math.max(0, Math.min(1, status.focus?.level ?? 0)) : 0;

  // ── T13a 派生量 ──
  const needsById = new Map((affectStatus?.needs ?? []).map((row) => [row.need_id, row]));
  const episode: AffectEpisode | null = affectStatus?.episode ?? null;
  const appraisal = affectStatus?.last_appraisal ?? null;
  const visual = affectStatus?.visual ?? null;
  const ack = affectStatus?.last_ack ?? null;
  const sourceTags = deriveSourceTags(appraisal, visual, ack);
  const configuredMode: AffectMode = settings?.mode ?? affectStatus?.configured_mode ?? 'shadow';
  const effectiveMode: AffectMode | null = affectStatus?.effective_mode ?? null;
  const probabilities = appraisal?.probabilities
    ? Object.entries(appraisal.probabilities).sort((a, b) => b[1] - a[1])
    : [];
  const evidenceRefs = episode?.evidence_refs ?? [];
  const lastIntent = affectStatus?.last_intent as
    | { intent_id?: string; intent_version?: number }
    | null
    | undefined;
  const feedbackAvailable = !!lastIntent?.intent_id && typeof lastIntent.intent_version === 'number';

  // ── T13b 派生量（B12 删除与跨仓回执） ──
  const deletionStatus = deletionDisplayStatus(deletion);
  const deletionFailureList = deletionFailures(deletion);
  const deletionDeleted = deletionStatus === 'deleted';
  const deletionNeedsAgentId = deletionScope === 'session' || deletionScope === 'episode';
  /** 已撤回的授权项（撤回后提示删除入口；默认未授权不算撤回，只有真实撤回留痕才算） */
  const revokedConsentKeys = Array.from(
    new Set([
      ...(consents?.items ?? []).filter((row) => !!row.revoked_at).map((row) => row.consent_key),
      ...Object.keys(consentRevokedAt),
    ]),
  );
  const deletionStatusLabel = (status: DeletionDisplayStatus) =>
    status === 'indeterminate'
      ? t('management.autonomy.privacy.deletion.statusIndeterminate')
      : t(`management.autonomy.privacy.deletion.status.${deletionStateCopy(status)}`);
  const deletionStatusTone = (status: DeletionDisplayStatus) => {
    switch (status) {
      case 'deleted':
        return 'positive' as const;
      case 'failed':
        return 'danger' as const;
      case 'pending_retry':
        return 'warning' as const;
      case 'indeterminate':
        return 'dashed' as const;
      default:
        return 'neutral' as const;
    }
  };

  const needSourceLabel = (source: string) => {
    const suffix = NEED_SOURCE_KEYS[source];
    return suffix
      ? t(`management.autonomy.affect.needs.source.${suffix}`)
      : t('management.autonomy.affect.needs.source.unknown');
  };

  const sourceTagLabel = (tag: SourceTagId) => {
    switch (tag) {
      case 'rule':
        return t('management.autonomy.affect.source.rule');
      case 'jev':
        return t('management.autonomy.affect.source.jev');
      case 'manual':
        return t('management.autonomy.affect.source.manual');
      case 'independent_llm':
        return t('management.autonomy.affect.source.independentLlm');
      case 'visual_uncalibrated':
        return t('management.autonomy.affect.source.visualUncalibrated');
      case 'applied':
        return t('management.autonomy.affect.source.applied', { units: ack?.units ?? 0 });
      default:
        return t('management.autonomy.affect.source.notInjected');
    }
  };

  const sourceTagTone = (tag: SourceTagId) => {
    switch (tag) {
      case 'jev':
        return 'primary' as const;
      case 'applied':
        return 'positive' as const;
      case 'not_injected':
        return 'warning' as const;
      case 'visual_uncalibrated':
        return 'dashed' as const;
      default:
        return 'neutral' as const;
    }
  };

  return (
    <div className="mx-auto max-w-6xl space-y-6">
      <div className="flex items-center justify-between gap-4">
        <div className="min-w-0 space-y-1">
          <p className="text-sm text-muted-foreground">{t('management.autonomy.subtitle')}</p>
          {/* 常驻免责（不可折叠，§4.3） */}
          <p className="text-[10px] text-muted-foreground" data-testid="affect-disclaimer">
            {t('management.autonomy.disclaimer')}
          </p>
        </div>
        <button
          type="button"
          onClick={() => void load()}
          aria-label={t('management.autonomy.refresh')}
          className="flex shrink-0 items-center gap-1.5 rounded-lg border border-[var(--glass-border)] px-3 py-1.5 text-xs text-muted-foreground transition-colors hover:bg-[rgba(255,255,255,0.06)]"
        >
          <RefreshCw className="h-3.5 w-3.5" />
          {t('management.autonomy.refresh')}
        </button>
      </div>

      {isLoading ? (
        <SkeletonList rows={3} label={t('common.loading')} />
      ) : loadError ? (
        <div className="glass-panel space-y-3 p-8 text-center">
          <AlertTriangle className="mx-auto h-8 w-8 text-red-400" />
          <p className="text-sm text-red-400">{t('management.common.loadFailed')}</p>
          <button
            type="button"
            onClick={() => void load()}
            className="rounded-lg border border-[var(--glass-border)] px-4 py-1.5 text-xs transition-colors hover:bg-[rgba(255,255,255,0.06)]"
          >
            {t('management.common.retry')}
          </button>
        </div>
      ) : (
        <>
          {/* ── 状态卡片 ── */}
          <div className="glass-panel space-y-4 p-4">
            <div className="flex flex-wrap items-center justify-between gap-3">
              <div className="flex items-center gap-2">
                <HeartPulse className="h-4 w-4 text-primary" />
                <h3 className="text-sm font-semibold">{t('management.autonomy.statusTitle')}</h3>
                <span
                  className={cn('rounded px-2 py-0.5 text-[10px] font-medium', statusMeta.badgeCls)}
                >
                  {t(`management.autonomy.statusBadge.${statusMeta.badgeKey}`)}
                </span>
              </div>
            </div>

            {active ? (
              <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
                <div className="rounded-lg bg-[rgba(255,255,255,0.04)] p-3">
                  <p className="text-[10px] text-muted-foreground">
                    {t('management.autonomy.lastAction')}
                  </p>
                  <p className="mt-0.5 truncate text-sm font-medium">
                    {status.last_action || t('management.autonomy.emptyValue')}
                  </p>
                </div>
                <div className="rounded-lg bg-[rgba(255,255,255,0.04)] p-3">
                  <p className="text-[10px] text-muted-foreground">
                    {t('management.autonomy.lastCycleAt')}
                  </p>
                  <p className="mt-0.5 truncate text-sm font-medium">
                    {status.last_cycle_at
                      ? new Date(status.last_cycle_at).toLocaleString()
                      : t('management.autonomy.emptyValue')}
                  </p>
                </div>
              </div>
            ) : (
              <div className="flex items-center gap-3 rounded-lg bg-[rgba(255,255,255,0.04)] p-4">
                <Ban className="h-5 w-5 shrink-0 text-muted-foreground" />
                <div className="min-w-0">
                  <p className="text-sm font-medium">{t('management.autonomy.disabledTitle')}</p>
                  <p className="text-xs text-muted-foreground">
                    {t('management.autonomy.disabledHint')}
                  </p>
                </div>
              </div>
            )}
          </div>

          {/* ── 四维动机（B2：旧四维逐字段不变 + 新 4 项扩展） ── */}
          <div className="glass-panel space-y-3 p-4">
            <div className="flex items-center gap-2">
              <Sparkles className="h-4 w-4 text-primary" />
              <h3 className="text-sm font-semibold">{t('management.autonomy.motivationsTitle')}</h3>
            </div>
            {active ? (
              <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
                {MOTIVATION_KEYS.map((key) => (
                  <div key={key} className="space-y-1">
                    <div className="flex items-center justify-between text-xs">
                      <span className="text-muted-foreground">
                        {t(`management.autonomy.motivation.${key}`)}
                      </span>
                      <span className="tabular-nums font-medium">
                        {Math.round((motivations[key] ?? 0) * 100)}%
                      </span>
                    </div>
                    <Bar pct={motivations[key] ?? 0} tone={MOTIVATION_TONES[key]} />
                  </div>
                ))}
              </div>
            ) : (
              <p className="text-xs text-muted-foreground">
                {t('management.autonomy.motivationsDisabledHint')}
              </p>
            )}

            {/* B2-L2：新增 4 项 needs（同形态 + source 标签 + confidence） */}
            {active && (
              <div className="space-y-3 border-t border-[var(--glass-border)]/60 pt-3">
                <p className="text-[10px] text-muted-foreground">
                  {t('management.autonomy.affect.needs.tendencyNote')}
                </p>
                {EXTRA_NEED_KEYS.every((key) => !needsById.has(key)) ? (
                  <p className="text-xs text-muted-foreground" data-testid="affect-needs-unavailable">
                    {t('management.autonomy.affect.needs.unavailable')}
                  </p>
                ) : (
                  <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
                    {EXTRA_NEED_KEYS.map((key) => {
                      const row = needsById.get(key);
                      const value = Math.max(0, Math.min(1, row?.value ?? 0));
                      return (
                        <div key={key} className="space-y-1" data-testid={`affect-need-${key}`}>
                          <div className="flex items-center justify-between gap-2 text-xs">
                            <span className="flex items-center gap-1.5 text-muted-foreground">
                              {t(`management.autonomy.affect.needs.${key}`)}
                              <Tag>{needSourceLabel(row?.source ?? '')}</Tag>
                            </span>
                            <span className="shrink-0 tabular-nums font-medium">
                              {Math.round(value * 100)}%
                            </span>
                          </div>
                          <Bar pct={value} tone={EXTRA_NEED_TONES[key]} />
                          <p className="text-[10px] text-muted-foreground">
                            {t('management.autonomy.affect.needs.confidence', {
                              pct: Math.round((row?.confidence ?? 0) * 100),
                            })}
                            {key === 'safety'
                              ? ` · ${t('management.autonomy.affect.needs.safetyNote')}`
                              : ''}
                          </p>
                        </div>
                      );
                    })}
                  </div>
                )}
              </div>
            )}

            {active && (
              <div
                data-testid="autonomy-focus"
                className="space-y-1 rounded-lg bg-[rgba(255,255,255,0.04)] p-3"
              >
                <p className="text-[10px] text-muted-foreground">
                  {t('management.autonomy.focusTitle')}
                </p>
                {focusTopic ? (
                  <>
                    <div className="flex items-center justify-between gap-3 text-xs">
                      <span className="truncate font-medium">{focusTopic}</span>
                      <span className="shrink-0 tabular-nums text-muted-foreground">
                        {t('management.autonomy.focusLevel', {
                          pct: Math.round(focusLevel * 100),
                        })}
                      </span>
                    </div>
                    <Bar pct={focusLevel} tone="bg-fuchsia-400" testId="autonomy-focus-bar" />
                  </>
                ) : (
                  <p className="text-xs text-muted-foreground">
                    {t('management.autonomy.focusEmpty')}
                  </p>
                )}
              </div>
            )}
          </div>

          {/* ── 控制区 ── */}
          <div className="glass-panel space-y-3 p-4">
            <h3 className="text-sm font-semibold">{t('management.autonomy.controlTitle')}</h3>
            <div className="flex flex-wrap items-center gap-2">
              {!active ? (
                <button
                  type="button"
                  onClick={() => void handleControl('enable')}
                  disabled={!!busyAction}
                  className="flex items-center gap-1.5 rounded-lg bg-primary px-3 py-1.5 text-xs font-medium text-primary-foreground transition-opacity hover:opacity-85 disabled:opacity-50"
                >
                  <Power className="h-3.5 w-3.5" />
                  {t('management.autonomy.enable')}
                </button>
              ) : (
                <>
                  <button
                    type="button"
                    onClick={() => void handleControl('disable')}
                    disabled={!!busyAction}
                    className="flex items-center gap-1.5 rounded-lg border border-[var(--glass-border)] px-3 py-1.5 text-xs text-muted-foreground transition-colors hover:bg-[rgba(255,255,255,0.06)] disabled:opacity-50"
                  >
                    <Power className="h-3.5 w-3.5" />
                    {t('management.autonomy.disable')}
                  </button>
                  {status.status === 'running' ? (
                    <button
                      type="button"
                      onClick={() => void handleControl('pause')}
                      disabled={!!busyAction}
                      className="flex items-center gap-1.5 rounded-lg border border-[var(--glass-border)] px-3 py-1.5 text-xs text-muted-foreground transition-colors hover:bg-[rgba(255,255,255,0.06)] disabled:opacity-50"
                    >
                      <Pause className="h-3.5 w-3.5" />
                      {t('management.autonomy.pause')}
                    </button>
                  ) : (
                    <button
                      type="button"
                      onClick={() => void handleControl('resume')}
                      disabled={!!busyAction}
                      className="flex items-center gap-1.5 rounded-lg border border-[var(--glass-border)] px-3 py-1.5 text-xs text-muted-foreground transition-colors hover:bg-[rgba(255,255,255,0.06)] disabled:opacity-50"
                    >
                      <Play className="h-3.5 w-3.5" />
                      {t('management.autonomy.resume')}
                    </button>
                  )}
                </>
              )}
              <label className="flex cursor-pointer items-center gap-2 text-xs text-muted-foreground">
                <input
                  type="checkbox"
                  checked={config?.auto_start ?? false}
                  onChange={() => void handleToggleAutoStart()}
                  disabled={!config || !!busyAction}
                  className="h-4 w-4 accent-pink-500"
                />
                {t('management.autonomy.autoStart')}
              </label>
            </div>
            {actionError && (
              <p className="text-xs text-red-400">{t('management.autonomy.actionFailed')}</p>
            )}
          </div>

          {/* ── B4 行为回放（审计） ── */}
          <div className="glass-panel space-y-3 p-4">
            <div className="flex items-center justify-between gap-2">
              <h3 className="text-sm font-semibold">{t('management.autonomy.auditTitle')}</h3>
              <span className="text-[10px] text-muted-foreground">
                {t('management.autonomy.auditTotal', { count: auditTotal })}
              </span>
            </div>

            {auditError ? (
              <p className="py-6 text-center text-xs text-red-400">
                {t('management.autonomy.auditLoadFailed')}
              </p>
            ) : auditItems.length === 0 ? (
              <p className="py-6 text-center text-sm text-muted-foreground">
                {t('management.autonomy.auditEmpty')}
              </p>
            ) : (
              <div className="overflow-x-auto">
                <table className="w-full text-left text-xs">
                  <thead>
                    <tr className="border-b border-[var(--glass-border)] text-muted-foreground">
                      <th className="px-3 py-2 font-medium">{t('management.autonomy.colTimestamp')}</th>
                      <th className="px-3 py-2 font-medium">{t('management.autonomy.colAction')}</th>
                      <th className="px-3 py-2 font-medium">{t('management.autonomy.colTarget')}</th>
                      <th className="px-3 py-2 font-medium">{t('management.autonomy.colResult')}</th>
                      <th className="px-3 py-2 font-medium">{t('management.autonomy.colTrigger')}</th>
                    </tr>
                  </thead>
                  <tbody>
                    {auditItems.map((item, i) => (
                      <tr
                        key={`${item.timestamp}-${item.action}-${i}`}
                        className="border-b border-[var(--glass-border)]/50 last:border-0"
                      >
                        <td className="whitespace-nowrap px-3 py-2 text-muted-foreground">
                          {new Date(item.timestamp).toLocaleString()}
                        </td>
                        <td className="px-3 py-2 font-medium">{item.action}</td>
                        <td className="px-3 py-2 text-muted-foreground">
                          {item.target || t('management.autonomy.emptyValue')}
                        </td>
                        <td className="px-3 py-2">
                          {item.result ? (
                            <span
                              className={cn(
                                'rounded px-1.5 py-0.5 text-[10px] font-medium',
                                item.result === 'success' && 'bg-emerald-500/15 text-emerald-400',
                                item.result === 'failed' && 'bg-red-500/15 text-red-400',
                                item.result === 'blocked' && 'bg-amber-500/15 text-amber-400',
                                item.result === 'skipped' &&
                                  'bg-[rgba(255,255,255,0.08)] text-muted-foreground',
                              )}
                            >
                              {t(`management.autonomy.result.${item.result}`)}
                            </span>
                          ) : (
                            t('management.autonomy.emptyValue')
                          )}
                        </td>
                        <td className="px-3 py-2 text-muted-foreground">
                          {item.trigger_reason || t('management.autonomy.emptyValue')}
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            )}

            {!auditError && auditItems.length < auditTotal && (
              <button
                type="button"
                onClick={() => void handleLoadMore()}
                disabled={isLoadingMore}
                className="w-full rounded-lg border border-[var(--glass-border)] py-1.5 text-xs text-muted-foreground transition-colors hover:bg-[rgba(255,255,255,0.06)] disabled:opacity-50"
              >
                {isLoadingMore
                  ? t('management.autonomy.loadingMore')
                  : t('management.autonomy.loadMore')}
              </button>
            )}
          </div>

          {/* ── B5 模式与生成影响开关 ── */}
          <div className="glass-panel space-y-4 p-4" data-testid="affect-mode-panel">
            <div className="flex items-center gap-2">
              <SlidersHorizontal className="h-4 w-4 text-primary" />
              <h3 className="text-sm font-semibold">
                {t('management.autonomy.affect.mode.title')}
              </h3>
            </div>

            <div className="flex flex-wrap items-center gap-4 text-xs">
              <span className="text-muted-foreground">
                {t('management.autonomy.affect.mode.configured')}：
                <span className="font-medium text-foreground">
                  {t(`management.autonomy.affect.mode.${configuredMode}`)}
                </span>
              </span>
              <span className="text-muted-foreground">
                {t('management.autonomy.affect.mode.effective')}：
                <span className="font-medium text-foreground" data-testid="affect-effective-mode">
                  {effectiveMode
                    ? t(`management.autonomy.affect.mode.${effectiveMode}`)
                    : t('management.autonomy.emptyValue')}
                </span>
              </span>
              {affectStatus?.forced_off && (
                <Tag tone="warning" testId="affect-forced-off">
                  {t('management.autonomy.affect.mode.forcedOff', {
                    cause: t(`management.autonomy.affect.mode.cause.${affectStatus.cause}`),
                  })}
                </Tag>
              )}
              {affectError && (
                <Tag tone="danger" testId="affect-status-error">
                  {t('management.common.loadFailed')}
                </Tag>
              )}
            </div>

            <div className="flex flex-wrap gap-2">
              {MODE_ORDER.map((mode) => {
                const selected = configuredMode === mode;
                return (
                  <button
                    key={mode}
                    type="button"
                    role="radio"
                    aria-checked={selected}
                    onClick={() => void handleModeChange(mode)}
                    disabled={!settings || settingsBusy}
                    data-testid={`affect-mode-${mode}`}
                    className={cn(
                      'rounded-lg border px-3 py-1.5 text-xs transition-colors disabled:opacity-50',
                      selected
                        ? 'border-primary/60 bg-primary/15 text-primary'
                        : 'border-[var(--glass-border)] text-muted-foreground hover:bg-[rgba(255,255,255,0.06)]',
                    )}
                  >
                    {t(`management.autonomy.affect.mode.${mode}`)}
                  </button>
                );
              })}
            </div>
            <p className="text-[10px] text-muted-foreground">
              {t(`management.autonomy.affect.mode.hint.${configuredMode}`)}
            </p>
            {configuredMode === 'shadow' && (
              <p className="text-[10px] text-amber-400" data-testid="affect-shadow-notice">
                {t('management.autonomy.affect.mode.shadowNotice')}
              </p>
            )}

            <div className="space-y-2 border-t border-[var(--glass-border)]/60 pt-3">
              {(!settings || settingsError) && (
                <p className="text-xs text-red-400" data-testid="affect-settings-error">
                  {t('management.autonomy.affect.switch.loadFailed')}
                </p>
              )}
              {MODE_ORDER.length > 0 &&
                SWITCH_KEYS.map((row) => {
                  const enabledSwitch = !!(settings && settings[row.switch]);
                  const egress = affectStatus?.effective_egress?.[row.testId];
                  const egressKey = egressLabelKey(egress);
                  return (
                    <div key={row.testId} className="flex flex-wrap items-center gap-2">
                      <button
                        type="button"
                        role="switch"
                        aria-checked={enabledSwitch}
                        onClick={() => void handleToggleSwitch(row.switch)}
                        disabled={!settings || settingsBusy}
                        data-testid={`affect-switch-${row.testId}`}
                        className={cn(
                          'flex items-center gap-2 rounded-lg border px-3 py-1.5 text-xs transition-colors disabled:opacity-50',
                          enabledSwitch
                            ? 'border-primary/60 bg-primary/15 text-primary'
                            : 'border-[var(--glass-border)] text-muted-foreground hover:bg-[rgba(255,255,255,0.06)]',
                        )}
                      >
                        {t(`management.autonomy.affect.switch.${row.label}`)}
                        <span className="text-[10px]">{enabledSwitch ? '●' : '○'}</span>
                      </button>
                      <Tag
                        tone={
                          egressKey === 'applied'
                            ? 'positive'
                            : egressKey === 'unknown'
                              ? 'dashed'
                              : 'neutral'
                        }
                        testId={`affect-egress-${row.testId}`}
                      >
                        {t(`management.autonomy.affect.switch.egress.${egressKey}`)}
                      </Tag>
                      {row.testId === 'visual_influence' &&
                        enabledSwitch &&
                        visual !== null &&
                        !visual.calibration_passed && (
                          <Tag tone="warning" testId="affect-visual-gate">
                            {t('management.autonomy.affect.switch.visualGateBlocked')}
                          </Tag>
                        )}
                    </div>
                  );
                })}
              {settingsActionError && (
                <p className="text-xs text-red-400" data-testid="affect-settings-action-error">
                  {t('management.autonomy.actionFailed')}
                </p>
              )}
            </div>

            {/* 立即归零（二次确认；不承诺当轮撤销） */}
            <div className="space-y-2 border-t border-[var(--glass-border)]/60 pt-3">
              {!resetArmed ? (
                <button
                  type="button"
                  onClick={() => {
                    setResetArmed(true);
                    setResetError(false);
                  }}
                  disabled={resetBusy}
                  data-testid="affect-reset-arm"
                  className="flex items-center gap-1.5 rounded-lg border border-red-500/40 px-3 py-1.5 text-xs text-red-400 transition-colors hover:bg-red-500/10 disabled:opacity-50"
                >
                  <RotateCcw className="h-3.5 w-3.5" />
                  {t('management.autonomy.affect.reset.action')}
                </button>
              ) : (
                <div className="space-y-2 rounded-lg bg-[rgba(255,255,255,0.04)] p-3">
                  <p className="text-[10px] text-muted-foreground">
                    {t('management.autonomy.affect.reset.confirmHint')}
                  </p>
                  <div className="flex flex-wrap items-center gap-2">
                    <button
                      type="button"
                      onClick={() => void handleReset()}
                      disabled={resetBusy}
                      data-testid="affect-reset-confirm"
                      className="rounded-lg bg-red-500/15 px-3 py-1.5 text-xs font-medium text-red-400 transition-opacity hover:opacity-85 disabled:opacity-50"
                    >
                      {t('management.autonomy.affect.reset.confirm')}
                    </button>
                    <button
                      type="button"
                      onClick={() => setResetArmed(false)}
                      disabled={resetBusy}
                      className="rounded-lg border border-[var(--glass-border)] px-3 py-1.5 text-xs text-muted-foreground disabled:opacity-50"
                    >
                      {t('management.autonomy.affect.reset.cancel')}
                    </button>
                  </div>
                </div>
              )}
              {resetNotice && (
                <p className="text-[10px] text-emerald-400" data-testid="affect-reset-notice">
                  {t('management.autonomy.affect.reset.done', {
                    at: new Date(resetNotice.at).toLocaleTimeString(),
                    version: resetNotice.version,
                  })}
                  {' · '}
                  {t('management.autonomy.affect.reset.nextTurnOnly')}
                </p>
              )}
              {resetError && (
                <p className="text-xs text-red-400" data-testid="affect-reset-error">
                  {t('management.autonomy.affect.reset.failed')}
                </p>
              )}
            </div>
          </div>

          {/* ── B6 情绪 episode ── */}
          <div className="glass-panel space-y-3 p-4" data-testid="affect-episode-card">
            <div className="flex items-center gap-2">
              <Brain className="h-4 w-4 text-primary" />
              <h3 className="text-sm font-semibold">
                {t('management.autonomy.affect.episode.title')}
              </h3>
              {episode && (
                <Tag
                  tone={episode.status === 'active' ? 'positive' : 'neutral'}
                  testId="affect-episode-status"
                >
                  {t(`management.autonomy.affect.episode.status.${episode.status}`)}
                </Tag>
              )}
            </div>
            {!episode ? (
              <p className="text-xs text-muted-foreground" data-testid="affect-episode-empty">
                {t('management.autonomy.affect.episode.empty')}
              </p>
            ) : (
              <div className="grid grid-cols-2 gap-3 sm:grid-cols-4">
                {(
                  [
                    ['valence', episode.valence],
                    ['arousal', episode.arousal],
                    ['control', episode.control],
                    ['certainty', episode.certainty],
                  ] as Array<[string, number]>
                ).map(([key, value]) => (
                  <div key={key} className="space-y-1">
                    <p className="text-[10px] text-muted-foreground">
                      {t(`management.autonomy.affect.episode.${key}`)}
                    </p>
                    <p className="tabular-nums text-sm font-medium" data-testid={`affect-episode-${key}`}>
                      {value >= 0 ? '+' : ''}
                      {value.toFixed(2)}
                    </p>
                    <Bar pct={(Math.max(-1, Math.min(1, value)) + 1) / 2} tone="bg-cyan-400" />
                  </div>
                ))}
                <div className="space-y-1">
                  <p className="text-[10px] text-muted-foreground">
                    {t('management.autonomy.affect.episode.confidence')}
                  </p>
                  <p className="tabular-nums text-sm font-medium">
                    {Math.round((episode.confidence ?? 0) * 100)}%
                  </p>
                  <Bar pct={episode.confidence ?? 0} tone="bg-emerald-400" />
                </div>
              </div>
            )}
            {episode && (
              <p className="text-[10px] text-muted-foreground">
                {t('management.autonomy.affect.episode.evidenceCount', {
                  count: episode.evidence_count ?? evidenceRefs.length,
                })}
                {' · '}
                {t('management.autonomy.disclaimerEvidence')}
              </p>
            )}
          </div>

          {/* ── B7 判定概率与证据 ── */}
          <div className="glass-panel space-y-3 p-4" data-testid="affect-appraisal-card">
            <div className="flex flex-wrap items-center gap-2">
              <Gauge className="h-4 w-4 text-primary" />
              <h3 className="text-sm font-semibold">
                {t('management.autonomy.affect.appraisal.title')}
              </h3>
              {sourceTags.map((tag) => (
                <Tag key={tag} tone={sourceTagTone(tag)} testId={`affect-source-tag-${tag}`}>
                  {sourceTagLabel(tag)}
                </Tag>
              ))}
              {appraisal?.degraded && (
                <Tag tone="warning" testId="affect-degraded-badge">
                  {t('management.autonomy.affect.appraisal.degraded')}
                </Tag>
              )}
            </div>

            {appraisal?.degraded && (
              <p className="text-[10px] text-amber-400" data-testid="affect-degraded-reason">
                {appraisal.reason
                  ? t('management.autonomy.affect.appraisal.degradedReason', {
                      reason: appraisal.reason,
                    })
                  : t('management.autonomy.affect.appraisal.degradedReasonMissing')}
              </p>
            )}

            <div className="space-y-2">
              <p className="text-[10px] text-muted-foreground">
                {t('management.autonomy.affect.appraisal.probabilityNote')}
              </p>
              {probabilities.length === 0 ? (
                <p className="text-xs text-muted-foreground" data-testid="affect-no-probability">
                  {t('management.autonomy.affect.appraisal.noProbability')}
                </p>
              ) : (
                <ul className="space-y-1" data-testid="affect-probability-list">
                  {probabilities.map(([label, value]) => {
                    const text = formatProbability(value);
                    return (
                      <li
                        key={label}
                        className="flex items-center justify-between gap-3 text-xs"
                      >
                        <span className="truncate text-muted-foreground">{label}</span>
                        <span className="shrink-0 tabular-nums font-medium">{text}</span>
                      </li>
                    );
                  })}
                </ul>
              )}
            </div>

            <div className="space-y-1 border-t border-[var(--glass-border)]/60 pt-3 text-[10px] text-muted-foreground">
              {evidenceRefs.length === 0 ? (
                <p>{t('management.autonomy.affect.appraisal.evidenceEmpty')}</p>
              ) : (
                <>
                  <p>
                    {t('management.autonomy.affect.appraisal.evidence', {
                      count: evidenceRefs.length,
                    })}
                  </p>
                  <ul className="space-y-0.5">
                    {evidenceRefs.slice(0, 5).map((ref, index) => (
                      <li key={index} className="truncate">
                        {String((ref as Record<string, unknown>).kind ?? '')} ·{' '}
                        {String((ref as Record<string, unknown>).id ?? '')}
                      </li>
                    ))}
                  </ul>
                </>
              )}
              <div className="flex flex-wrap gap-3">
                {appraisal?.head_version && (
                  <span>
                    {t('management.autonomy.affect.appraisal.headVersion', {
                      v: appraisal.head_version,
                    })}
                  </span>
                )}
                {appraisal?.prompt_version && (
                  <span>
                    {t('management.autonomy.affect.appraisal.promptVersion', {
                      v: appraisal.prompt_version,
                    })}
                  </span>
                )}
                {appraisal?.model_revision && (
                  <span>
                    {t('management.autonomy.affect.appraisal.modelRevision', {
                      v: appraisal.model_revision,
                    })}
                  </span>
                )}
              </div>
            </div>
          </div>

          {/* ── B8 视觉模式 ── */}
          <div className="glass-panel space-y-3 p-4" data-testid="affect-visual-card">
            <div className="flex flex-wrap items-center gap-2">
              <Eye className="h-4 w-4 text-primary" />
              <h3 className="text-sm font-semibold">
                {t('management.autonomy.affect.visual.title')}
              </h3>
              <Tag
                tone={
                  visual?.calibration_passed
                    ? 'positive'
                    : visual?.visual_status === 'missing'
                      ? 'warning'
                      : 'dashed'
                }
                testId="affect-visual-status"
              >
                {t(
                  `management.autonomy.affect.visual.status.${visual?.visual_status ?? 'missing'}`,
                )}
              </Tag>
            </div>
            <div className="flex flex-wrap gap-3 text-[10px] text-muted-foreground">
              {visual?.calibration_source && (
                <span>
                  {t('management.autonomy.affect.visual.calibrationSource', {
                    v: visual.calibration_source,
                  })}
                </span>
              )}
              {visual?.expires_at && (
                <span>
                  {t('management.autonomy.affect.visual.expiresAt', {
                    v: new Date(visual.expires_at).toLocaleString(),
                  })}
                </span>
              )}
              {(visual?.visual_single_weight !== undefined ||
                visual?.visual_total_weight !== undefined) && (
                <span>
                  {t('management.autonomy.affect.visual.weights', {
                    single: visual?.visual_single_weight ?? 0,
                    total: visual?.visual_total_weight ?? 0,
                  })}
                </span>
              )}
            </div>
          </div>

          {/* ── B9 意图与注入时间线 ── */}
          <div className="glass-panel space-y-3 p-4" data-testid="affect-timeline-card">
            <div className="flex items-center justify-between gap-2">
              <h3 className="text-sm font-semibold">
                {t('management.autonomy.affect.timeline.title')}
              </h3>
              <span className="text-[10px] text-muted-foreground">
                {t('management.autonomy.auditTotal', { count: timelineTotal })}
              </span>
            </div>
            {timelineError ? (
              <div className="space-y-2 text-center">
                <p className="text-xs text-red-400" data-testid="affect-timeline-error">
                  {t('management.autonomy.affect.timeline.loadFailed')}
                </p>
                <button
                  type="button"
                  onClick={() => void loadTimeline(0, true)}
                  className="rounded-lg border border-[var(--glass-border)] px-3 py-1 text-xs text-muted-foreground"
                >
                  {t('management.common.retry')}
                </button>
              </div>
            ) : timeline.length === 0 ? (
              <p className="text-xs text-muted-foreground" data-testid="affect-timeline-empty">
                {t('management.autonomy.affect.timeline.empty')}
              </p>
            ) : (
              <ul className="space-y-2">
                {timeline.map((item, index) => (
                  <li
                    key={`${item.intent_id ?? 'intent'}-${index}`}
                    className="space-y-1 rounded-lg bg-[rgba(255,255,255,0.04)] p-3 text-xs"
                    data-testid="affect-timeline-item"
                  >
                    <div className="flex flex-wrap items-center gap-2">
                      <span className="font-medium">
                        {t('management.autonomy.affect.timeline.intent', {
                          id: item.intent_id ?? t('management.autonomy.emptyValue'),
                          version: item.intent_version ?? 0,
                        })}
                      </span>
                      <Tag tone={item.status === 'active' ? 'positive' : 'neutral'}>
                        {t('management.autonomy.affect.timeline.status', {
                          status: item.status,
                        })}
                      </Tag>
                      {item.ttl_s !== null && item.ttl_s !== undefined && (
                        <span className="text-[10px] text-muted-foreground">
                          {t('management.autonomy.affect.timeline.ttl', { s: item.ttl_s })}
                        </span>
                      )}
                    </div>
                    <div className="flex flex-wrap items-center gap-2 text-[10px] text-muted-foreground">
                      <span>
                        {item.a10
                          ? t('management.autonomy.affect.timeline.a10', {
                              verdict: item.a10.verdict ?? '—',
                              status: item.a10.a10_status ?? '—',
                            })
                          : t('management.autonomy.affect.timeline.notDeterminable')}
                      </span>
                      <span>
                        {item.ack
                          ? t('management.autonomy.affect.timeline.ack', {
                              applied: String(item.ack.applied),
                              units: item.ack.units,
                            })
                          : t('management.autonomy.affect.timeline.notDeterminable')}
                      </span>
                      {item.candidate_execution_hash && (
                        <span>
                          {t('management.autonomy.affect.timeline.candidateHash', {
                            hash: `${item.candidate_execution_hash.slice(0, 12)}…`,
                          })}
                        </span>
                      )}
                    </div>
                  </li>
                ))}
              </ul>
            )}
            {!timelineError && timeline.length < timelineTotal && (
              <button
                type="button"
                onClick={() => void handleLoadMoreTimeline()}
                disabled={timelineLoadingMore}
                className="w-full rounded-lg border border-[var(--glass-border)] py-1.5 text-xs text-muted-foreground transition-colors hover:bg-[rgba(255,255,255,0.06)] disabled:opacity-50"
              >
                {timelineLoadingMore
                  ? t('management.autonomy.affect.timeline.loadingMore')
                  : t('management.autonomy.affect.timeline.loadMore')}
              </button>
            )}
          </div>

          {/* ── B10 手动校准与反馈 ── */}
          <div className="glass-panel space-y-4 p-4" data-testid="affect-calibration-panel">
            <h3 className="text-sm font-semibold">
              {t('management.autonomy.affect.calibration.title')}
            </h3>

            <div className="flex flex-wrap items-end gap-3">
              <label className="flex flex-col gap-1 text-[10px] text-muted-foreground">
                {t('management.autonomy.affect.calibration.need')}
                <select
                  value={calibrationNeed}
                  onChange={(event) => setCalibrationNeed(event.target.value)}
                  data-testid="affect-calibration-need"
                  className="rounded-lg border border-[var(--glass-border)] bg-transparent px-2 py-1 text-xs text-foreground"
                >
                  {Array.from(needsById.keys()).map((needId) => (
                    <option key={needId} value={needId}>
                      {needId}
                    </option>
                  ))}
                </select>
              </label>
              <label className="flex flex-col gap-1 text-[10px] text-muted-foreground">
                {t('management.autonomy.affect.calibration.delta')}
                <input
                  type="number"
                  step="0.01"
                  value={calibrationDelta}
                  onChange={(event) => setCalibrationDelta(event.target.value)}
                  data-testid="affect-calibration-delta"
                  className="w-24 rounded-lg border border-[var(--glass-border)] bg-transparent px-2 py-1 text-xs text-foreground"
                />
              </label>
              <button
                type="button"
                onClick={() => void handleCalibration()}
                disabled={calibrationBusy || !affectStatus}
                data-testid="affect-calibration-apply"
                className="rounded-lg bg-primary px-3 py-1.5 text-xs font-medium text-primary-foreground transition-opacity hover:opacity-85 disabled:opacity-50"
              >
                {t('management.autonomy.affect.calibration.apply')}
              </button>
            </div>

            {calibrationNeed === 'safety' && (
              <button
                type="button"
                role="switch"
                aria-checked={calibrationConfirmed}
                onClick={() => setCalibrationConfirmed((prev) => !prev)}
                data-testid="affect-calibration-confirm-safety"
                className={cn(
                  'rounded-lg border px-3 py-1.5 text-xs transition-colors',
                  calibrationConfirmed
                    ? 'border-primary/60 bg-primary/15 text-primary'
                    : 'border-[var(--glass-border)] text-muted-foreground',
                )}
              >
                {t('management.autonomy.affect.needs.confirmSafety')}
              </button>
            )}

            {calibrationResult && (
              <p className="text-[10px] text-emerald-400" data-testid="affect-calibration-result">
                {t('management.autonomy.affect.calibration.applied', {
                  before: calibrationResult.before.toFixed(2),
                  after: calibrationResult.after.toFixed(2),
                  delta: calibrationResult.delta.toFixed(2),
                })}
              </p>
            )}
            {calibrationError && (
              <p className="text-xs text-red-400" data-testid="affect-calibration-error">
                {t('management.autonomy.affect.calibration.failed')}
              </p>
            )}

            <p className="text-[10px] text-muted-foreground" data-testid="affect-emotion-readonly">
              {t('management.autonomy.affect.emotionEdit.unavailable')}
            </p>

            <div className="space-y-2 border-t border-[var(--glass-border)]/60 pt-3">
              <p className="text-xs font-medium">
                {t('management.autonomy.affect.feedback.title')}
              </p>
              {!feedbackAvailable && (
                <p className="text-[10px] text-muted-foreground" data-testid="affect-feedback-unavailable">
                  {t('management.autonomy.affect.feedback.noIntent')}
                </p>
              )}
              <div className="flex flex-wrap gap-2">
                {(
                  [
                    ['appropriate', 'appropriate'],
                    ['too_strong', 'tooStrong'],
                    ['uncomfortable', 'uncomfortable'],
                  ] as Array<['appropriate' | 'too_strong' | 'uncomfortable', string]>
                ).map(([rating, label]) => (
                  <button
                    key={rating}
                    type="button"
                    onClick={() => void handleFeedback(rating)}
                    disabled={!feedbackAvailable || feedbackBusy !== null}
                    data-testid={`affect-feedback-${rating}`}
                    className="rounded-lg border border-[var(--glass-border)] px-3 py-1.5 text-xs text-muted-foreground transition-colors hover:bg-[rgba(255,255,255,0.06)] disabled:opacity-50"
                  >
                    {t(`management.autonomy.affect.feedback.${label}`)}
                  </button>
                ))}
              </div>
              {feedbackRecordedAt && (
                <p className="text-[10px] text-emerald-400" data-testid="affect-feedback-recorded">
                  {t('management.autonomy.affect.feedback.recorded', {
                    at: new Date(feedbackRecordedAt).toLocaleTimeString(),
                  })}
                  {' · '}
                  {t('management.autonomy.affect.feedback.contractGap')}
                </p>
              )}
              {feedbackError && (
                <p className="text-xs text-red-400" data-testid="affect-feedback-error">
                  {t('management.autonomy.affect.feedback.failed')}
                </p>
              )}
            </div>
          </div>

          {/* ── B11 授权与隐私 ── */}
          <div className="glass-panel space-y-3 p-4" data-testid="privacy-consent-panel">
            <div className="flex items-center gap-2">
              <ShieldCheck className="h-4 w-4 text-primary" />
              <h3 className="text-sm font-semibold">{t('management.autonomy.privacy.title')}</h3>
            </div>
            {consentError && (
              <p className="text-xs text-red-400" data-testid="privacy-consent-error">
                {t('management.autonomy.privacy.loadFailed')}
              </p>
            )}
            <div className="space-y-2">
              {(consents?.items ?? []).map((row) => {
                const revokedAt = row.revoked_at ?? consentRevokedAt[row.consent_key] ?? null;
                const labelSuffix = CONSENT_LABEL_KEYS[row.consent_key];
                return (
                  <div
                    key={row.consent_key}
                    className="flex flex-wrap items-center justify-between gap-2 rounded-lg bg-[rgba(255,255,255,0.04)] p-2"
                    data-testid={`privacy-consent-${row.consent_key}`}
                  >
                    <span className="text-xs text-muted-foreground">
                      {labelSuffix
                        ? t(`management.autonomy.privacy.consent.${labelSuffix}`)
                        : row.consent_key}
                    </span>
                    <span className="flex items-center gap-2">
                      <button
                        type="button"
                        role="switch"
                        aria-checked={row.granted}
                        disabled={consentBusy !== null}
                        onClick={() => void handleToggleConsent(row.consent_key, row.granted)}
                        data-testid={`privacy-consent-switch-${row.consent_key}`}
                        className={cn(
                          'rounded-lg border px-3 py-1 text-[10px] transition-colors disabled:opacity-50',
                          row.granted
                            ? 'border-primary/60 bg-primary/15 text-primary'
                            : 'border-[var(--glass-border)] text-muted-foreground',
                        )}
                      >
                        {row.granted
                          ? t('management.autonomy.privacy.granted')
                          : t('management.autonomy.privacy.revoked')}
                      </button>
                      {revokedAt && (
                        <span className="text-[10px] text-muted-foreground">
                          {t('management.autonomy.privacy.revokedAt', {
                            at: new Date(revokedAt).toLocaleTimeString(),
                          })}
                        </span>
                      )}
                    </span>
                  </div>
                );
              })}
              {!consents && (
                <p className="text-xs text-muted-foreground" data-testid="privacy-consent-unknown">
                  {t('management.autonomy.privacy.unknown')}
                </p>
              )}
            </div>
            {/* 撤回只停止采集，不宣称"已清理"（§3.6-3 两类事实分开陈说） */}
            <p className="text-[10px] text-muted-foreground">
              {t('management.autonomy.privacy.revokeStopOnly')}
            </p>
          </div>

          {/* ── B12 删除与跨仓回执（T13b）：只有两仓 ok 且旧 ref 不可读才显示"已删除" ── */}
          <div className="glass-panel space-y-3 p-4" data-testid="deletion-panel">
            <div className="flex items-center gap-2">
              <Trash2 className="h-4 w-4 text-muted-foreground" />
              <h3 className="text-sm font-semibold">
                {t('management.autonomy.privacy.deletion.title')}
              </h3>
            </div>
            <p className="text-[10px] text-muted-foreground">
              {t('management.autonomy.privacy.deletion.note')}
            </p>

            {/* 撤回授权后提示删除入口（对齐 §3.6-3：停止采集与删除历史分开陈说） */}
            {revokedConsentKeys.length > 0 && (
              <p
                className="text-[10px] text-amber-400"
                data-testid="deletion-consent-revoked-hint"
              >
                {t('management.autonomy.privacy.deletion.revokedHint', {
                  total: revokedConsentKeys.length,
                })}
              </p>
            )}

            <div className="flex flex-wrap items-end gap-2 border-t border-[var(--glass-border)]/60 pt-3">
              <label className="flex flex-col gap-1 text-[10px] text-muted-foreground">
                {t('management.autonomy.privacy.deletion.create.scope')}
                <select
                  value={deletionScope}
                  onChange={(event) => setDeletionScope(event.target.value as DeletionScope)}
                  data-testid="deletion-scope"
                  className="rounded-lg border border-[var(--glass-border)] bg-transparent px-2 py-1 text-xs text-foreground"
                >
                  {DELETION_SCOPE_ORDER.map((scope) => (
                    <option key={scope} value={scope}>
                      {t(DELETION_SCOPE_LABEL_KEYS[scope])}
                    </option>
                  ))}
                </select>
              </label>
              <label className="flex flex-col gap-1 text-[10px] text-muted-foreground">
                {t('management.autonomy.privacy.deletion.create.targetId')}
                <input
                  value={deletionTargetId}
                  onChange={(event) => setDeletionTargetId(event.target.value)}
                  data-testid="deletion-target-id"
                  className="w-40 rounded-lg border border-[var(--glass-border)] bg-transparent px-2 py-1 text-xs text-foreground"
                />
              </label>
              {deletionNeedsAgentId && (
                <label className="flex flex-col gap-1 text-[10px] text-muted-foreground">
                  {t('management.autonomy.privacy.deletion.create.agentId')}
                  <input
                    value={deletionAgentId}
                    onChange={(event) => setDeletionAgentId(event.target.value)}
                    data-testid="deletion-agent-id"
                    className="w-32 rounded-lg border border-[var(--glass-border)] bg-transparent px-2 py-1 text-xs text-foreground"
                  />
                </label>
              )}
              <button
                type="button"
                role="switch"
                aria-checked={deletionIncludeHistory}
                onClick={() => setDeletionIncludeHistory((prev) => !prev)}
                data-testid="deletion-include-history"
                className={cn(
                  'rounded-lg border px-2 py-1 text-[10px] transition-colors',
                  deletionIncludeHistory
                    ? 'border-primary/60 bg-primary/15 text-primary'
                    : 'border-[var(--glass-border)] text-muted-foreground',
                )}
              >
                {t('management.autonomy.privacy.deletion.create.includeHistory')}
              </button>
              <button
                type="button"
                onClick={() => void handleCreateDeletion()}
                disabled={deletionBusy}
                data-testid="deletion-create"
                className="rounded-lg bg-primary px-3 py-1.5 text-xs font-medium text-primary-foreground transition-opacity hover:opacity-85 disabled:opacity-50"
              >
                {deletionBusy
                  ? t('management.autonomy.privacy.deletion.create.submitting')
                  : t('management.autonomy.privacy.deletion.create.submit')}
              </button>
            </div>

            {deletionError === 'invalid' && (
              <p className="text-xs text-red-400" data-testid="deletion-create-invalid">
                {t('management.autonomy.privacy.deletion.create.invalid')}
              </p>
            )}
            {deletionError === 'create' && (
              <p className="text-xs text-red-400" data-testid="deletion-create-error">
                {t('management.autonomy.privacy.deletion.create.failed')}
              </p>
            )}
            {deletionError === 'refresh' && (
              <p className="text-xs text-red-400" data-testid="deletion-refresh-error">
                {t('management.autonomy.privacy.deletion.loadFailed')}
              </p>
            )}

            {!deletion ? (
              <p className="text-xs text-muted-foreground" data-testid="deletion-empty">
                {t('management.autonomy.privacy.deletion.noReceipt')}
              </p>
            ) : (
              <div
                className="space-y-2 rounded-lg bg-[rgba(255,255,255,0.04)] p-3"
                data-testid="deletion-receipt"
              >
                <div className="flex flex-wrap items-center gap-2">
                  <span className="text-[10px] text-muted-foreground">
                    {t('management.autonomy.privacy.deletion.deletionId')}
                  </span>
                  <span className="font-mono text-[10px]" data-testid="deletion-id">
                    {deletion.deletion_id}
                  </span>
                  <Tag tone={deletionStatusTone(deletionStatus)} testId="deletion-status">
                    {deletionStatusLabel(deletionStatus)}
                  </Tag>
                  <button
                    type="button"
                    onClick={() => void refreshDeletion('manual')}
                    disabled={deletionRefreshing}
                    data-testid="deletion-refresh"
                    className="ml-auto rounded-lg border border-[var(--glass-border)] px-2 py-1 text-[10px] text-muted-foreground transition-colors hover:bg-[rgba(255,255,255,0.06)] disabled:opacity-50"
                  >
                    {deletionRefreshing
                      ? t('management.autonomy.privacy.deletion.refreshing')
                      : t('management.autonomy.privacy.deletion.refresh')}
                  </button>
                </div>

                <p className="text-[10px] text-muted-foreground" data-testid="deletion-counts">
                  {t('management.autonomy.privacy.deletion.counts', {
                    cxo: deletion.cxo?.deleted ?? 0,
                    cxS: deletion.cx_s?.deleted ?? 0,
                  })}
                </p>

                <p className="text-[10px] text-muted-foreground" data-testid="deletion-slo">
                  {t('management.autonomy.privacy.deletion.sloTarget', {
                    seconds: deletion.slo_target_s ?? deletion.slo?.target_s ?? 60,
                  })}
                </p>

                <p className="text-[10px] text-muted-foreground" data-testid="deletion-epoch">
                  {deletionDeleted
                    ? t('management.autonomy.privacy.deletion.redactedReplay', {
                        epoch: deletion.deletion_epoch,
                      })
                    : t('management.autonomy.privacy.deletion.epoch', {
                        epoch: deletion.deletion_epoch,
                      })}
                </p>

                {deletionStatus === 'indeterminate' && (
                  <p className="text-xs text-amber-400" data-testid="deletion-indeterminate">
                    {t('management.autonomy.privacy.deletion.evidenceMismatch')}
                  </p>
                )}

                {(deletionStatus === 'failed' ||
                  deletionStatus === 'pending_retry' ||
                  deletionFailureList.length > 0) && (
                  <div className="space-y-1" data-testid="deletion-failures">
                    <p className="text-[10px] font-medium text-amber-400">
                      {t('management.autonomy.privacy.deletion.failures')}
                    </p>
                    <ul className="space-y-0.5">
                      {deletionFailureList.length > 0 ? (
                        deletionFailureList.map((item) => (
                          <li
                            key={item}
                            className="font-mono text-[10px] text-red-400"
                            data-testid="deletion-failure-item"
                          >
                            {item}
                          </li>
                        ))
                      ) : (
                        <li
                          className="text-[10px] text-muted-foreground"
                          data-testid="deletion-failure-empty"
                        >
                          {t('management.autonomy.privacy.deletion.failuresEmpty')}
                        </li>
                      )}
                    </ul>
                    {!deletionDeleted && (
                      <p className="text-[10px] text-amber-400" data-testid="deletion-old-refs">
                        {t('management.autonomy.privacy.deletion.oldRefsReadable')}
                      </p>
                    )}
                  </div>
                )}

                {(deletionStatus === 'failed' || deletionStatus === 'pending_retry') && (
                  <p className="text-[10px] text-amber-400" data-testid="deletion-next-retry">
                    {deletion.next_retry_at
                      ? t('management.autonomy.privacy.deletion.nextRetryAt', {
                          at: new Date(deletion.next_retry_at).toLocaleTimeString(),
                        })
                      : t('management.autonomy.privacy.deletion.nextRetryUnknown')}
                  </p>
                )}
              </div>
            )}
          </div>
        </>
      )}
    </div>
  );
}
