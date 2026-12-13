import { describe, it, expect, beforeAll, afterEach, vi } from 'vitest';
import { act, render, screen, fireEvent, cleanup, waitFor } from '@testing-library/react';
import AutonomyPage, {
  deletionConfirmedDeleted,
  deletionDisplayStatus,
  deletionFailures,
  deletionShouldPoll,
  deletionStateCopy,
  deriveSourceTags,
  egressLabelKey,
  formatProbability,
  isApplied,
} from './AutonomyPage';
import i18n from '../../i18n';
import { autonomyApi } from '@/api/clients/autonomy';
import type { DeletionAggregate } from '@/api/clients/autonomy';
import type {
  AffectSettings,
  AffectStatus,
  AffectTimelinePage,
  AutonomyConfig,
  AutonomyStatus,
  PrivacyConsents,
} from '@/api/types';

/**
 * T13a 新增区块（B5–B12）与纯函数测试，对齐
 * `contracts/design/t13_ui_privacy.md` §4.1（来源标签）/§4.2（R1–R9）/§7.1（C1–C8）；
 * B12（T13b 删除与跨仓回执）对齐 §5.3 五态映射与 §7.5 AC-9 #12。
 *
 * 打桩口径：autonomyApi 整体打桩（沿用既有 AutonomyPage.test.tsx 风格）；
 * 新增端点缺失时页面必须降级（分区错误态）而不是整页崩溃。
 */
vi.mock('@/api/clients/autonomy', () => ({
  autonomyApi: {
    getStatus: vi.fn(),
    control: vi.fn(),
    getAudit: vi.fn(),
    getConfig: vi.fn(),
    updateConfig: vi.fn(),
    getAffectStatus: vi.fn(),
    getAffectSettings: vi.fn(),
    updateAffectSettings: vi.fn(),
    getAffectTimeline: vi.fn(),
    resetAffect: vi.fn(),
    submitCalibration: vi.fn(),
    submitFeedback: vi.fn(),
    getConsents: vi.fn(),
    updateConsent: vi.fn(),
    createDeletion: vi.fn(),
    getDeletion: vi.fn(),
  },
}));

const mocked = vi.mocked(autonomyApi);

const STATUS: AutonomyStatus = {
  status: 'running',
  motivations: { curiosity: 0.8, social_need: 0.5, creative_drive: 0.6, fatigue: 0.2 },
  focus: { topic: 'AI 芯片出口管制', level: 0.7 },
  last_action: 'write_post',
  last_cycle_at: '2026-08-22T10:00:00Z',
};

const CONFIG = {
  enabled: true,
  auto_start: true,
  agent_id: 'default',
  loop_interval_minutes: 15,
  rss_sources: [],
  search: { mcp_server_name: 'free-search-mcp', fallback_rss: true },
  schedule: {
    wake_time: '08:00',
    sleep_time: '02:00',
    golden_start: '19:00',
    golden_end: '23:00',
    diary_time: '02:00',
    quiet_windows: [],
  },
  platforms: [],
  permissions: { allowed_actions: [], blocked_actions: [] },
  safety: {
    content_gate_enabled: true,
    persona_check_enabled: true,
    post_rate_per_hour: 5,
    user_online_sleep: true,
    leave_mode_authorize: true,
  },
  store_path: '',
} as AutonomyConfig;

const SETTINGS: AffectSettings = {
  mode: 'shadow',
  prompt_context_enabled: false,
  tts_enabled: false,
  steer_enabled: false,
  visual_influence_enabled: false,
  updated_at: '2026-12-12T10:00:00Z',
};

const CONSENTS: PrivacyConsents = {
  version: 1,
  items: [
    { consent_key: 'text_observation', granted: true, updated_at: null, revoked_at: null },
    { consent_key: 'asr_observation', granted: false, updated_at: null, revoked_at: null },
    { consent_key: 'camera_capture', granted: false, updated_at: '2026-12-12T10:00:00Z', revoked_at: '2026-12-12T10:00:00Z' },
    { consent_key: 'screen_capture', granted: false, updated_at: null, revoked_at: null },
    { consent_key: 'video_capture', granted: false, updated_at: null, revoked_at: null },
    { consent_key: 'raw_media_retention', granted: false, updated_at: null, revoked_at: null },
    { consent_key: 'visual_latent_retention', granted: false, updated_at: null, revoked_at: null },
    { consent_key: 'research_export', granted: false, updated_at: null, revoked_at: null },
  ],
};

const AFFECT: AffectStatus = {
  state_version: 7,
  motivations: { curiosity: 0.8, social_need: 0.5, creative_drive: 0.6, fatigue: 0.2 },
  needs: [
    { need_id: 'curiosity', value: 0.8, confidence: 1, source: 'appraisal', updated_at: '' },
    { need_id: 'social_need', value: 0.5, confidence: 1, source: 'v1_time', updated_at: '' },
    { need_id: 'creative_drive', value: 0.6, confidence: 1, source: 'action_success', updated_at: '' },
    { need_id: 'fatigue', value: 0.2, confidence: 1, source: 'v1_time', updated_at: '' },
    { need_id: 'belonging', value: 0.3, confidence: 0.8, source: 'appraisal', updated_at: '' },
    { need_id: 'competence', value: 0.4, confidence: 0.8, source: 'action_success', updated_at: '' },
    { need_id: 'autonomy', value: 0.5, confidence: 0.8, source: 'manual', updated_at: '' },
    { need_id: 'safety', value: 0.8, confidence: 1, source: 'migration', updated_at: '' },
  ],
  focus: { topic: 'AI 芯片出口管制', level: 0.7 },
  episode: {
    episode_id: 'episode-1',
    started_at: '2026-12-12T09:00:00Z',
    valence: -0.4,
    arousal: 0.6,
    control: 0.3,
    certainty: 0.5,
    confidence: 0.62,
    status: 'active',
    evidence_refs: [{ kind: 'event', id: 'evt-1' }],
    evidence_count: 1,
  },
  last_appraisal: {
    source: 'jev',
    degraded: false,
    reason: null,
    probabilities: { curiosity: 0.7, fatigue: 0.3 },
    probabilities_source: 'model',
    confidence: 0.62,
    question_id: 'q-curiosity-1',
    head_version: 'head-choice-token-v1',
    prompt_version: 'prompt-v3',
    model_revision: 'qwen3.6-35b-a3b',
    calibration_version: 'calib-v2',
  },
  visual: {
    visual_status: 'calibrated',
    calibration_passed: true,
    calibration_source: 't10a_registry',
    visual_single_weight: 0.2,
    visual_total_weight: 0.3,
    has_evidence: true,
  },
  effective_mode: 'enabled',
  configured_mode: 'enabled',
  cause: 'ok',
  forced_off: false,
  effective_egress: { prompt_context: null, tts: false, steer: true, visual_influence: true },
  last_intent: { intent_id: 'intent-9', intent_version: 3 },
  last_ack: {
    intent_id: 'intent-9',
    applied: true,
    units: 2,
    degraded: false,
    t4_ms: 10,
    t5_ms: 6,
    stream_started: true,
  },
  degraded_reasons: [],
};

const TIMELINE: AffectTimelinePage = {
  total: 2,
  items: [
    {
      intent_id: 'intent-9',
      intent_version: 3,
      state_version: 7,
      status: 'active',
      ttl_s: 30,
      expires_at: '2026-12-12T10:00:30Z',
      candidate_execution_hash: 'a'.repeat(64),
      a10: { verdict: 'pass', a10_status: 'passed', coverage: { mode: 'exact', spec_count: 1 } },
      ack: { applied: true, units: 2, degraded: false },
      at: '2026-12-12T10:00:00Z',
    },
    {
      intent_id: 'intent-8',
      intent_version: 2,
      state_version: 6,
      status: 'superseded',
      a10: null,
      ack: null,
      at: '2026-12-12T09:00:00Z',
    },
  ],
};

// ── B12 删除回执（DeletionAggregate）样例：五态 + 判据冲突 ──

const DELETION_BASE = {
  deletion_id: 'del-abc123',
  deletion_epoch: 4,
  failures: [] as string[],
  next_retry_at: null,
  cxo: { delete_ok: true, deleted: 3 },
  cx_s: { delete_ok: true, deleted: 2, status: 'deleted', failures: [] as string[] },
  slo: { target_s: 60, elapsed_s: 1.2, met: true },
  slo_target_s: 60,
};

const DEL_ACCEPTED: DeletionAggregate = {
  ...DELETION_BASE,
  status: 'accepted',
  all_old_refs_unreadable: false,
  cxo: { delete_ok: false, deleted: 0 },
  cx_s: { delete_ok: false, deleted: 0, status: null, failures: [] },
  slo: { target_s: 60, elapsed_s: null, met: null },
};

const DEL_PROPAGATING: DeletionAggregate = {
  ...DELETION_BASE,
  status: 'propagating',
  all_old_refs_unreadable: false,
  cx_s: { delete_ok: false, deleted: 0, status: 'propagating', failures: [] },
  slo: { target_s: 60, elapsed_s: null, met: null },
};

const DEL_DELETED: DeletionAggregate = {
  ...DELETION_BASE,
  status: 'deleted',
  all_old_refs_unreadable: true,
};

const DEL_FAILED: DeletionAggregate = {
  ...DELETION_BASE,
  status: 'failed',
  all_old_refs_unreadable: false,
  failures: ['cx_s_unavailable:timeout'],
  next_retry_at: '2026-12-12T12:00:05Z',
  cx_s: { delete_ok: false, deleted: 0, status: 'failed', failures: ['cx_s_scope_empty'] },
};

const DEL_PENDING_RETRY: DeletionAggregate = {
  ...DELETION_BASE,
  status: 'pending_retry',
  all_old_refs_unreadable: false,
  failures: ['cx_s_status:pending_retry'],
  next_retry_at: '2026-12-12T12:00:08Z',
  cx_s: { delete_ok: false, deleted: 0, status: 'pending_retry', failures: [] },
};

/** 服务端自称 deleted，但 CX-S 未成功 → 不得显示"已删除" */
const DEL_MISMATCH: DeletionAggregate = {
  ...DELETION_BASE,
  status: 'deleted',
  all_old_refs_unreadable: true,
  cx_s: { delete_ok: false, deleted: 0, status: null, failures: [] },
};

function primeAll(overrides?: {
  status?: AffectStatus;
  settings?: AffectSettings | null;
  timeline?: AffectTimelinePage | null;
  consents?: PrivacyConsents | null;
}) {
  mocked.getStatus.mockResolvedValue(STATUS);
  mocked.getConfig.mockResolvedValue(CONFIG);
  mocked.getAudit.mockResolvedValue({ items: [], total: 0 });
  mocked.getAffectStatus.mockResolvedValue(overrides?.status ?? AFFECT);
  mocked.getAffectSettings.mockResolvedValue(
    overrides && 'settings' in overrides ? overrides.settings ?? null : SETTINGS,
  );
  mocked.getAffectTimeline.mockResolvedValue(
    overrides && 'timeline' in overrides ? overrides.timeline ?? null : TIMELINE,
  );
  mocked.getConsents.mockResolvedValue(
    overrides && 'consents' in overrides ? overrides.consents ?? null : CONSENTS,
  );
}

describe('T13a 纯函数（来源标签 / 概率 / 出站三态 / 删除文案）', () => {
  it('deriveSourceTags：jev 仅在 model 且未降级时出现，且不借用 rule 标签', () => {
    const tags = deriveSourceTags(
      { source: 'jev', degraded: false, probabilities_source: 'model' },
      { visual_status: 'calibrated', calibration_passed: true },
      { applied: true, units: 2, degraded: false },
    );
    expect(tags).toContain('jev');
    expect(tags).not.toContain('rule');
    expect(tags).toContain('applied');
    expect(tags).not.toContain('not_injected');
    expect(tags).not.toContain('visual_uncalibrated');
  });

  it('deriveSourceTags：degraded 的 jev 不得算 jev，规则推断单独成标签', () => {
    const tags = deriveSourceTags(
      { source: 'rule', degraded: true, probabilities_source: 'rule' },
      { visual_status: 'missing', calibration_passed: false },
      { applied: false, units: 0, degraded: true },
    );
    expect(tags).toContain('rule');
    expect(tags).not.toContain('jev');
    expect(tags).toContain('visual_uncalibrated');
    expect(tags).toContain('not_injected');
    expect(tags).not.toContain('applied');
  });

  it('deriveSourceTags：独立 LLM 固定以"契约待补"标签承载（不借用 jev/rule）', () => {
    const tags = deriveSourceTags(null, null, null);
    expect(tags).toEqual(['independent_llm', 'visual_uncalibrated']);
  });

  it('isApplied：applied && units>0 && degraded=false 才是生效', () => {
    expect(isApplied({ applied: true, units: 1, degraded: false })).toBe(true);
    expect(isApplied({ applied: true, units: 0, degraded: true })).toBe(false);
    expect(isApplied({ applied: true, units: 2, degraded: true })).toBe(false);
    expect(isApplied({ applied: false, units: 2, degraded: false })).toBe(false);
    expect(isApplied(null)).toBe(false);
  });

  it('formatProbability：缺失一律 null（禁止 0%/50% 占位）', () => {
    expect(formatProbability(undefined)).toBeNull();
    expect(formatProbability(null)).toBeNull();
    expect(formatProbability(Number.NaN)).toBeNull();
    expect(formatProbability(0.7)).toBe('70.0%');
    expect(formatProbability(0)).toBe('0.0%');
  });

  it('egressLabelKey：null 落到 unknown，不得落到 notSent', () => {
    expect(egressLabelKey(true)).toBe('applied');
    expect(egressLabelKey(false)).toBe('notSent');
    expect(egressLabelKey(null)).toBe('unknown');
    expect(egressLabelKey(undefined)).toBe('unknown');
  });

  it('deletionStateCopy：五态各自独立文案（只有 deleted 是"已删除"）', () => {
    const keys = [
      deletionStateCopy('accepted'),
      deletionStateCopy('propagating'),
      deletionStateCopy('deleted'),
      deletionStateCopy('failed'),
      deletionStateCopy('pending_retry'),
    ];
    expect(new Set(keys).size).toBe(5);
    expect(deletionStateCopy('pending_retry')).toBe('pendingRetry');
  });

  it('deletionConfirmedDeleted：只认两仓 ok + 旧 ref 不可读 + 无失败项', () => {
    expect(deletionConfirmedDeleted(DEL_DELETED)).toBe(true);
    expect(deletionConfirmedDeleted(DEL_MISMATCH)).toBe(false);
    expect(deletionConfirmedDeleted({ ...DEL_DELETED, all_old_refs_unreadable: false })).toBe(false);
    expect(deletionConfirmedDeleted({ ...DEL_DELETED, failures: ['cxo_old_refs_readable:e1'] })).toBe(
      false,
    );
    expect(deletionConfirmedDeleted({ ...DEL_DELETED, cxo: { delete_ok: false, deleted: 3 } })).toBe(
      false,
    );
    expect(deletionConfirmedDeleted(null)).toBe(false);
    expect(deletionConfirmedDeleted(undefined)).toBe(false);
  });

  it('deletionDisplayStatus：自称 deleted 但判据不满足时降级为 indeterminate', () => {
    expect(deletionDisplayStatus(DEL_ACCEPTED)).toBe('accepted');
    expect(deletionDisplayStatus(DEL_PROPAGATING)).toBe('propagating');
    expect(deletionDisplayStatus(DEL_DELETED)).toBe('deleted');
    expect(deletionDisplayStatus(DEL_FAILED)).toBe('failed');
    expect(deletionDisplayStatus(DEL_PENDING_RETRY)).toBe('pending_retry');
    expect(deletionDisplayStatus(DEL_MISMATCH)).toBe('indeterminate');
    expect(deletionDisplayStatus(null)).toBe('indeterminate');
    // 未知状态不得冒充任一已知态
    expect(
      deletionDisplayStatus({ ...DEL_DELETED, status: 'exploded' as never }),
    ).toBe('indeterminate');
  });

  it('deletionFailures：合并两仓失败项并去重', () => {
    expect(deletionFailures(DEL_FAILED)).toEqual([
      'cx_s_unavailable:timeout',
      'cx_s_scope_empty',
    ]);
    expect(deletionFailures(DEL_DELETED)).toEqual([]);
    expect(deletionFailures(null)).toEqual([]);
  });

  it('deletionShouldPoll：只有 accepted/propagating/pending_retry 需要轮询', () => {
    expect(deletionShouldPoll(DEL_ACCEPTED)).toBe(true);
    expect(deletionShouldPoll(DEL_PROPAGATING)).toBe(true);
    expect(deletionShouldPoll(DEL_PENDING_RETRY)).toBe(true);
    expect(deletionShouldPoll(DEL_DELETED)).toBe(false);
    expect(deletionShouldPoll(DEL_FAILED)).toBe(false);
    expect(deletionShouldPoll(DEL_MISMATCH)).toBe(false);
    expect(deletionShouldPoll(null)).toBe(false);
  });
});

describe('T13a 区块渲染（B5–B12）', () => {
  beforeAll(async () => {
    await i18n.changeLanguage('zh-CN');
  });

  afterEach(() => {
    cleanup();
    vi.clearAllMocks();
  });

  it('C1 全量数据：13 区块与来源标签齐备，实际出站三态各自渲染', async () => {
    primeAll();
    render(<AutonomyPage />);

    // B5 模式面板 + 配置/有效模式
    expect(await screen.findByTestId('affect-mode-panel')).toBeInTheDocument();
    expect(screen.getByTestId('affect-effective-mode')).toHaveTextContent('启用');
    // B6 episode 四维
    expect(screen.getByTestId('affect-episode-valence')).toHaveTextContent('-0.40');
    expect(screen.getByTestId('affect-episode-arousal')).toHaveTextContent('0.60');
    // B7 概率与来源标签
    expect(screen.getByTestId('affect-probability-list')).toBeInTheDocument();
    expect(screen.getByTestId('affect-source-tag-jev')).toBeInTheDocument();
    expect(screen.getByTestId('affect-source-tag-applied')).toBeInTheDocument();
    expect(screen.getByTestId('affect-source-tag-independent_llm')).toBeInTheDocument();
    expect(screen.queryByTestId('affect-source-tag-visual_uncalibrated')).not.toBeInTheDocument();
    // B8 视觉已校准
    expect(screen.getByTestId('affect-visual-status')).toHaveTextContent('视觉已校准');
    // B9 时间线两段（第二段缺失 → 当前不可判定）
    expect(screen.getAllByTestId('affect-timeline-item')).toHaveLength(2);
    expect(screen.getAllByText('当前不可判定').length).toBeGreaterThanOrEqual(2);
    // B5 出站三态：prompt_context=null → 当前不可判定；steer=true → 已生效；tts=false → 未发出
    expect(screen.getByTestId('affect-egress-prompt_context')).toHaveTextContent('当前不可判定');
    expect(screen.getByTestId('affect-egress-steer')).toHaveTextContent('已生效');
    expect(screen.getByTestId('affect-egress-tts')).toHaveTextContent('未发出');
    // B10/B11/B12
    expect(screen.getByTestId('affect-calibration-panel')).toBeInTheDocument();
    expect(screen.getByTestId('privacy-consent-panel')).toBeInTheDocument();
    expect(screen.getByTestId('deletion-panel')).toBeInTheDocument();
    expect(screen.getByTestId('deletion-empty')).toBeInTheDocument();
    // 常驻免责
    expect(screen.getByTestId('affect-disclaimer')).toHaveTextContent('非心理诊断');
    // 新增 4 项 needs
    expect(screen.getByTestId('affect-need-safety')).toBeInTheDocument();
  });

  it('C2 空态：无 episode / 无概率 / 无时间线各自专属文案，不出现 0% 与"中性"', async () => {
    primeAll({
      status: {
        ...AFFECT,
        episode: null,
        last_appraisal: null,
        visual: {
          visual_status: 'missing',
          calibration_passed: false,
          calibration_source: 'unavailable',
          has_evidence: false,
        },
        effective_egress: {
          prompt_context: false,
          tts: false,
          steer: false,
          visual_influence: false,
        },
        last_intent: null,
        last_ack: null,
      },
      timeline: { items: [], total: 0 },
    });
    render(<AutonomyPage />);

    expect(await screen.findByTestId('affect-episode-empty')).toHaveTextContent(
      '暂无进行中的情绪 episode',
    );
    expect(screen.getByTestId('affect-no-probability')).toHaveTextContent('无概率');
    expect(screen.getByTestId('affect-timeline-empty')).toBeInTheDocument();
    expect(screen.getByTestId('affect-visual-status')).toHaveTextContent('视觉证据缺失');
    expect(screen.queryByTestId('affect-episode-valence')).not.toBeInTheDocument();
    expect(screen.getByTestId('affect-feedback-unavailable')).toBeInTheDocument();
    // 情绪首版只读
    expect(screen.getByTestId('affect-emotion-readonly')).toHaveTextContent('只读');
  });

  it('C4 降级：degraded 徽章 + 原因；视觉缺失显示"证据缺失"而非"中性"', async () => {
    primeAll({
      status: {
        ...AFFECT,
        last_appraisal: {
          source: 'rule',
          degraded: true,
          reason: 'jev_timeout',
          probabilities: null,
          probabilities_source: 'rule',
        },
        visual: {
          visual_status: 'uncalibrated',
          calibration_passed: false,
          calibration_source: 'unavailable',
          has_evidence: true,
        },
      },
    });
    render(<AutonomyPage />);

    expect(await screen.findByTestId('affect-degraded-badge')).toBeInTheDocument();
    expect(screen.getByTestId('affect-degraded-reason')).toHaveTextContent('jev_timeout');
    expect(screen.getByTestId('affect-source-tag-visual_uncalibrated')).toBeInTheDocument();
    expect(screen.getByTestId('affect-visual-status')).toHaveTextContent('视觉未校准');
    expect(screen.queryByText('视觉判定为中性')).not.toBeInTheDocument();
    // visual_influence 开关开且未校准 → 门槛提示
    expect(screen.queryByTestId('affect-visual-gate')).not.toBeInTheDocument();
  });

  it('C5 失败无伪成功：模式切换 4xx → 行内错误 + 回滚到服务端旧值 + 无成功文案', async () => {
    primeAll();
    mocked.updateAffectSettings.mockRejectedValue(new Error('请求失败: 422'));
    render(<AutonomyPage />);

    const modeButton = await screen.findByTestId('affect-mode-observe');
    fireEvent.click(modeButton);

    await waitFor(() => {
      expect(mocked.updateAffectSettings).toHaveBeenCalledWith({ mode: 'observe' });
    });
    expect(await screen.findByTestId('affect-settings-action-error')).toBeInTheDocument();
    // 服务端旧值仍是 shadow（回滚），未出现"已切换"类文案
    expect(screen.getByTestId('affect-effective-mode')).not.toHaveTextContent('观察');
    expect(mocked.getAffectSettings).toHaveBeenCalledTimes(2);
  });

  it('C5b 归零失败不显示"已归零"', async () => {
    primeAll({
      status: { ...AFFECT, effective_mode: 'off', cause: 'mode_off', configured_mode: 'off' },
    });
    mocked.resetAffect.mockRejectedValue(new Error('请求失败: 503'));
    render(<AutonomyPage />);

    fireEvent.click(await screen.findByTestId('affect-reset-arm'));
    fireEvent.click(await screen.findByTestId('affect-reset-confirm'));

    expect(await screen.findByTestId('affect-reset-error')).toBeInTheDocument();
    expect(screen.queryByTestId('affect-reset-notice')).not.toBeInTheDocument();
  });

  it('C7 effective_egress=null 显示"当前不可判定"且不落到"未注入"', async () => {
    primeAll({
      status: {
        ...AFFECT,
        last_ack: null,
        effective_egress: {
          prompt_context: null,
          tts: null,
          steer: null,
          visual_influence: null,
        },
      },
    });
    render(<AutonomyPage />);

    expect(await screen.findByTestId('affect-egress-prompt_context')).toHaveTextContent(
      '当前不可判定',
    );
    expect(screen.getByTestId('affect-egress-steer')).toHaveTextContent('当前不可判定');
    expect(screen.queryByTestId('affect-source-tag-applied')).not.toBeInTheDocument();
  });

  it('B5 求交被压平：forced_off 时显示强制关闭原因', async () => {
    primeAll({
      status: {
        ...AFFECT,
        effective_mode: 'off',
        configured_mode: 'enabled',
        cause: 'enabled_false',
        forced_off: true,
        effective_egress: {
          prompt_context: false,
          tts: false,
          steer: false,
          visual_influence: false,
        },
        degraded_reasons: ['mode_forced_off:enabled_false'],
      },
    });
    render(<AutonomyPage />);

    const forced = await screen.findByTestId('affect-forced-off');
    expect(forced).toHaveTextContent('已强制关闭');
    expect(forced).toHaveTextContent('自主系统未启用');
    expect(screen.getByTestId('affect-effective-mode')).toHaveTextContent('关闭');
  });

  it('B5 读设置失败：开关禁用并提示"无法读取当前设置"，不显示默认开启', async () => {
    primeAll({ settings: null });
    render(<AutonomyPage />);

    expect(await screen.findByTestId('affect-settings-error')).toHaveTextContent(
      '无法读取当前设置',
    );
    expect(screen.getByTestId('affect-switch-steer')).toBeDisabled();
    expect(screen.getByTestId('affect-switch-steer')).toHaveAttribute('aria-checked', 'false');
  });

  it('B11 授权读失败：全部显示"未知"，不显示已开/已关', async () => {
    primeAll({ consents: null });
    render(<AutonomyPage />);

    expect(await screen.findByTestId('privacy-consent-unknown')).toHaveTextContent('未知');
    expect(screen.queryByTestId('privacy-consent-switch-text_observation')).not.toBeInTheDocument();
    expect(screen.getByTestId('deletion-panel')).toBeInTheDocument();
  });

  it('B11 撤回授权：显示"已撤回于"且不出现"已清理"合并文案', async () => {
    primeAll();
    mocked.updateConsent.mockResolvedValue({
      consent_key: 'text_observation',
      granted: false,
      updated_at: '2026-12-12T11:00:00Z',
      revoked_at: '2026-12-12T11:00:00Z',
    });
    render(<AutonomyPage />);

    fireEvent.click(await screen.findByTestId('privacy-consent-switch-text_observation'));

    await waitFor(() => {
      expect(mocked.updateConsent).toHaveBeenCalledWith({
        consent_key: 'text_observation',
        granted: false,
      });
    });
    expect(screen.getByTestId('privacy-consent-text_observation')).toHaveTextContent('已撤回');
    expect(screen.queryByText('已清理')).not.toBeInTheDocument();
  });

  it('B12 初始态：无回执时不显示任何"已删除"文案', async () => {
    primeAll();
    render(<AutonomyPage />);

    expect(await screen.findByTestId('deletion-empty')).toHaveTextContent('尚未创建删除请求');
    expect(screen.queryByTestId('deletion-receipt')).not.toBeInTheDocument();
    expect(screen.queryByTestId('deletion-status')).not.toBeInTheDocument();
  });

  it('B12 五态互斥：只有两仓 ok 且旧 ref 不可读才显示"已删除"（AC-9 #12）', async () => {
    const cases: Array<[DeletionAggregate, string]> = [
      [DEL_ACCEPTED, '已受理，等待传播'],
      [DEL_PROPAGATING, '正在删除'],
      [DEL_DELETED, '已删除'],
      [DEL_FAILED, '删除失败'],
      [DEL_PENDING_RETRY, '等待重试'],
      [DEL_MISMATCH, '当前不可判定'],
    ];

    for (const [aggregate, expected] of cases) {
      primeAll();
      mocked.createDeletion.mockResolvedValue(aggregate);
      render(<AutonomyPage />);

      fireEvent.change(await screen.findByTestId('deletion-target-id'), {
        target: { value: 'agent-1' },
      });
      fireEvent.click(screen.getByTestId('deletion-create'));

      await screen.findByTestId('deletion-receipt');
      const badge = screen.getByTestId('deletion-status');
      expect(badge).toHaveTextContent(expected);
      if (expected !== '已删除') {
        expect(badge).not.toHaveTextContent('已删除');
      }
      expect(screen.getByTestId('deletion-id')).toHaveTextContent('del-abc123');

      cleanup();
      vi.clearAllMocks();
    }
  });

  it('B12 failed/pending_retry：必须展示失败项与重试时间，且不得出现"已删除"', async () => {
    primeAll();
    mocked.createDeletion.mockResolvedValue(DEL_FAILED);
    render(<AutonomyPage />);

    fireEvent.change(await screen.findByTestId('deletion-target-id'), {
      target: { value: 'agent-1' },
    });
    fireEvent.click(screen.getByTestId('deletion-create'));
    await screen.findByTestId('deletion-receipt');

    expect(screen.getByTestId('deletion-status')).toHaveTextContent('删除失败');
    const failures = screen.getAllByTestId('deletion-failure-item');
    expect(failures[0]).toHaveTextContent('cx_s_unavailable:timeout');
    expect(failures[1]).toHaveTextContent('cx_s_scope_empty');
    expect(screen.getByTestId('deletion-next-retry')).toHaveTextContent('下次重试');
    expect(screen.getByTestId('deletion-old-refs')).toBeInTheDocument();
    // 两仓计数不得把单侧成功说成完成
    expect(screen.getByTestId('deletion-counts')).toHaveTextContent('CX-O 已删 3 条');
    expect(screen.getByTestId('deletion-counts')).toHaveTextContent('CX-S 已删 0 条');
    expect(screen.queryByText('已删除')).not.toBeInTheDocument();
  });

  it('B12 创建失败（501/超时）：错误态 + 无回执，不出现成功文案', async () => {
    primeAll();
    mocked.createDeletion.mockRejectedValue(new Error('请求失败: 501 Not Implemented'));
    render(<AutonomyPage />);

    fireEvent.change(await screen.findByTestId('deletion-target-id'), {
      target: { value: 'agent-1' },
    });
    fireEvent.click(screen.getByTestId('deletion-create'));

    expect(await screen.findByTestId('deletion-create-error')).toHaveTextContent('未受理');
    expect(screen.queryByTestId('deletion-receipt')).not.toBeInTheDocument();
    expect(screen.getByTestId('deletion-empty')).toBeInTheDocument();
  });

  it('B12 目标为空：行内校验错误且不发请求（session/episode 还需智能体 ID）', async () => {
    primeAll();
    render(<AutonomyPage />);

    fireEvent.click(await screen.findByTestId('deletion-create'));
    expect(await screen.findByTestId('deletion-create-invalid')).toBeInTheDocument();
    expect(mocked.createDeletion).not.toHaveBeenCalled();

    // 切到 session 作用域：只填 target 仍应被本地拦截（缺 agent_id）
    fireEvent.change(screen.getByTestId('deletion-scope'), { target: { value: 'session' } });
    expect(screen.getByTestId('deletion-agent-id')).toBeInTheDocument();
    fireEvent.change(screen.getByTestId('deletion-target-id'), {
      target: { value: 'session-1' },
    });
    fireEvent.click(screen.getByTestId('deletion-create'));
    expect(mocked.createDeletion).not.toHaveBeenCalled();
  });

  it('B12 手动刷新失败：保留上次回执 + 错误态，不改判为已删除', async () => {
    primeAll();
    mocked.createDeletion.mockResolvedValue(DEL_PROPAGATING);
    mocked.getDeletion.mockResolvedValue(null);
    render(<AutonomyPage />);

    fireEvent.change(await screen.findByTestId('deletion-target-id'), {
      target: { value: 'agent-1' },
    });
    fireEvent.click(screen.getByTestId('deletion-create'));
    await screen.findByTestId('deletion-receipt');

    fireEvent.click(screen.getByTestId('deletion-refresh'));

    expect(await screen.findByTestId('deletion-refresh-error')).toBeInTheDocument();
    expect(screen.getByTestId('deletion-status')).toHaveTextContent('正在删除');
    expect(screen.queryByText('已删除')).not.toBeInTheDocument();
  });

  it('B12 删除确认完成：刷新状态与时间线（回执为 deleted 才触发）', async () => {
    primeAll();
    mocked.createDeletion.mockResolvedValue(DEL_DELETED);
    render(<AutonomyPage />);
    await screen.findByTestId('deletion-panel');

    const affectCalls = mocked.getAffectStatus.mock.calls.length;
    const timelineCalls = mocked.getAffectTimeline.mock.calls.length;

    fireEvent.change(screen.getByTestId('deletion-target-id'), {
      target: { value: 'agent-1' },
    });
    fireEvent.click(screen.getByTestId('deletion-create'));

    await waitFor(() => {
      expect(mocked.getAffectStatus.mock.calls.length).toBe(affectCalls + 1);
      expect(mocked.getAffectTimeline.mock.calls.length).toBe(timelineCalls + 1);
    });
    expect(screen.getByTestId('deletion-epoch')).toHaveTextContent('redacted');
  });

  it('B12 轮询：非终态按间隔刷新，进入终态后停止', async () => {
    primeAll();
    vi.useFakeTimers();
    try {
      mocked.createDeletion.mockResolvedValue(DEL_PENDING_RETRY);
      mocked.getDeletion.mockResolvedValue(DEL_PENDING_RETRY);
      render(<AutonomyPage />);
      await act(async () => {});

      fireEvent.change(screen.getByTestId('deletion-target-id'), {
        target: { value: 'agent-1' },
      });
      fireEvent.click(screen.getByTestId('deletion-create'));
      await act(async () => {});

      expect(screen.getByTestId('deletion-status')).toHaveTextContent('等待重试');
      expect(mocked.getDeletion).not.toHaveBeenCalled();

      await act(async () => {
        vi.advanceTimersByTime(3000);
      });
      expect(mocked.getDeletion).toHaveBeenCalledTimes(1);
      expect(mocked.getDeletion).toHaveBeenCalledWith('del-abc123');

      // 下一轮拿到 deleted → 终态停止轮询
      mocked.getDeletion.mockResolvedValue(DEL_DELETED);
      await act(async () => {
        vi.advanceTimersByTime(3000);
      });
      expect(screen.getByTestId('deletion-status')).toHaveTextContent('已删除');

      const callsAtTerminal = mocked.getDeletion.mock.calls.length;
      await act(async () => {
        vi.advanceTimersByTime(9000);
      });
      expect(mocked.getDeletion.mock.calls.length).toBe(callsAtTerminal);
    } finally {
      vi.useRealTimers();
    }
  });

  it('B12 撤回授权后提示删除入口（默认未授权不算撤回）', async () => {
    primeAll();
    render(<AutonomyPage />);

    expect(await screen.findByTestId('deletion-consent-revoked-hint')).toHaveTextContent(
      '1 项授权已撤回',
    );
  });

  it('B12 无撤回留痕时不出现删除提示', async () => {
    primeAll({
      consents: {
        version: 1,
        items: CONSENTS.items.map((row) => ({ ...row, revoked_at: null })),
      },
    });
    render(<AutonomyPage />);

    expect(await screen.findByTestId('deletion-panel')).toBeInTheDocument();
    expect(screen.queryByTestId('deletion-consent-revoked-hint')).not.toBeInTheDocument();
  });
});
