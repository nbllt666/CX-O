/**
 * 梦境对话页（DreamPage）
 *
 * DreamTalk 双 LLM 梦境对话控制台（路由与 titleKey 不变）：
 * - 顶部：标题 / agent 选择（agentsApi.getAgents，回退 default）/ 刷新
 * - 入睡面板：模式选择（自动 / 记忆梦 / 天马行空 / 一夜无梦）+「记忆素材由 CX-O 记忆系统
 *   自动采集，无需手工输入」提示
 * - 梦境视图：模式徽标 + mode_reason、按角色着色的回合流、「继续做梦」与「醒来」
 * - 醒来视图：仅展示标题/余韵/情绪残留，原文需显式「查看梦境档案」打开
 * - 无梦视图：「今夜无梦」+ 原因 +「再来一晚」
 * - 历史侧栏：最近会话 / 梦境档案回看 /「只看梦醒摘要」
 * - 设置区：max_rounds / context_turns / 四档温度 / mode_weights（读写 /api/dreamtalk/config）
 * - 旧版生理信号折叠区：保留 physioApi 状态展示与启用开关（physio.ts 不删除）
 *
 * 不提供梦外聊天记录自动带入或手工记忆输入入口。无 QueryClientProvider，
 * 数据使用 useState + useEffect + useCallback 管理。
 */
import { useCallback, useEffect, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import {
  AlertTriangle,
  Archive,
  HeartPulse,
  Moon,
  Play,
  RefreshCw,
  Save,
  Send,
  Sunrise,
} from 'lucide-react';
import { agentsApi } from '@/api/clients/agents';
import { dreamApi } from '@/api/clients/dream';
import { physioApi } from '@/api/clients/physio';
import type {
  DreamTalkConfig,
  DreamTalkMode,
  DreamTalkRecall,
  DreamTalkSession,
  DreamTalkSessionView,
  DreamTalkStatus,
  DreamTalkTurn,
  PhysioConfig,
  PhysioStatus,
} from '@/api/types';
import type { BadgeVariant } from '@/components/ui-v2';
import { Badge, Button, Card, CardBody, Input } from '@/components/ui-v2';
import { cn } from '@/lib/utils';

/** 忙碌动作标记：用于禁用对应按钮，避免重复提交 */
type BusyAction =
  | 'start'
  | 'message'
  | 'continue'
  | 'wake'
  | 'open'
  | 'save-config'
  | 'save-physio';

/** 入睡模式选择项顺序（与后端模式枚举一致） */
const DREAM_MODES: DreamTalkMode[] = ['auto', 'memory', 'wild', 'dreamless'];

/** 模式徽标配色（Badge 无 info variant，按语义映射） */
const MODE_VARIANTS: Record<DreamTalkSession['mode'], BadgeVariant> = {
  memory: 'secondary',
  wild: 'anime',
  dreamless: 'default',
};

/** 回合说话人的徽标与气泡配色：导演偏紫、梦者偏蓝、醒者偏暖 */
const SPEAKER_VARIANTS: Record<DreamTalkTurn['speaker'], BadgeVariant> = {
  director: 'secondary',
  dreamer: 'default',
  awakened: 'warning',
};

const SPEAKER_BUBBLE: Record<DreamTalkTurn['speaker'], string> = {
  director: 'border-indigo-400/30 bg-indigo-500/10',
  dreamer: 'border-sky-400/30 bg-sky-500/10',
  awakened: 'border-amber-400/30 bg-amber-500/10',
};

/** 统一错误文案：优先使用归一化错误信息，兜底 i18n 文案 */
function describeError(error: unknown, fallbackText: string): string {
  if (error instanceof Error && error.message) return error.message;
  return fallbackText;
}

/** 数字输入转 number（空串按 0 处理，避免 NaN 写入草稿） */
function toNumber(value: string): number {
  if (value.trim() === '') return 0;
  const parsed = Number(value);
  return Number.isFinite(parsed) ? parsed : 0;
}

/** 格式化时间：空值回退占位符 */
function formatTime(value: string, fallback: string): string {
  if (!value) return fallback;
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? fallback : date.toLocaleString();
}

/** 单个梦境回合气泡 */
function TurnBubble({ turn }: { turn: DreamTalkTurn }) {
  const { t } = useTranslation();
  return (
    <div className={cn('rounded-lg border p-3', SPEAKER_BUBBLE[turn.speaker])}>
      <div className="mb-1 flex flex-wrap items-center gap-2">
        <Badge variant={SPEAKER_VARIANTS[turn.speaker]} size="sm">
          {t(`management.dream.speaker.${turn.speaker}`)}
        </Badge>
        {turn.flagged && (
          <span className="text-[10px] text-amber-500">
            {t('management.dream.dream.flagged')}
          </span>
        )}
      </div>
      <p className="whitespace-pre-wrap text-sm leading-relaxed">{turn.content}</p>
    </div>
  );
}

export default function DreamPage() {
  const { t } = useTranslation();

  // ── agent 与服务状态 ──
  const [agentId, setAgentId] = useState('default');
  const [agents, setAgents] = useState<{ id: string; name: string }[]>([]);
  const [agentsError, setAgentsError] = useState('');
  const [health, setHealth] = useState<DreamTalkStatus | null>(null);

  // ── 会话与历史 ──
  const [sessions, setSessions] = useState<DreamTalkSession[]>([]);
  const [recalls, setRecalls] = useState<DreamTalkRecall[]>([]);
  const [recallOnly, setRecallOnly] = useState(false);
  const [view, setView] = useState<DreamTalkSessionView | null>(null);
  const [archiveOpen, setArchiveOpen] = useState(false);
  const [mode, setMode] = useState<DreamTalkMode>('auto');
  const [interjectText, setInterjectText] = useState('');

  // ── 配置 ──
  const [configDraft, setConfigDraft] = useState<DreamTalkConfig | null>(null);
  const configSyncedRef = useRef(false);
  const [configSaved, setConfigSaved] = useState(false);

  // ── 旧版生理信号折叠区 ──
  const [physioStatus, setPhysioStatus] = useState<PhysioStatus | null>(null);
  const [physioConfig, setPhysioConfig] = useState<PhysioConfig | null>(null);
  const [physioEnabled, setPhysioEnabled] = useState(false);
  const [physioSaved, setPhysioSaved] = useState(false);

  // ── 通用状态 ──
  const [busy, setBusy] = useState<BusyAction | null>(null);
  const [error, setError] = useState('');
  const [initialLoading, setInitialLoading] = useState(true);

  const loadAgents = useCallback(async () => {
    setAgentsError('');
    try {
      const list = await agentsApi.getAgents();
      setAgents(
        list
          .map((agent) => ({ id: agent.id, name: agent.name || agent.id }))
          .filter((agent) => Boolean(agent.id)),
      );
    } catch (err) {
      setAgentsError(describeError(err, t('management.dream.loadFailed')));
    }
  }, [t]);

  const loadHistory = useCallback(async () => {
    const [sessionList, recallList] = await Promise.all([
      dreamApi.listSessions(agentId),
      dreamApi.listRecalls(agentId),
    ]);
    setSessions(sessionList ?? []);
    setRecalls(recallList ?? []);
  }, [agentId]);

  const loadConfig = useCallback(async () => {
    const data = await dreamApi.getConfig();
    if (!data) return;
    if (!configSyncedRef.current) {
      setConfigDraft(data);
      configSyncedRef.current = true;
    }
  }, []);

  const loadPhysio = useCallback(async () => {
    const [statusData, configData] = await Promise.all([
      physioApi.getStatus(),
      physioApi.getConfig().catch(() => null),
    ]);
    setPhysioStatus(statusData);
    if (configData) {
      setPhysioConfig(configData);
      setPhysioEnabled(configData.enabled);
    }
  }, []);

  /** 全量刷新：健康 / 历史 / 配置 / 生理信号（查询类失败仅降级，不阻断页面） */
  const refresh = useCallback(async () => {
    setError('');
    const healthData = await dreamApi.getHealth();
    setHealth(healthData);
    await Promise.all([loadHistory(), loadConfig(), loadPhysio()]);
    if (healthData === null) {
      setError(t('management.dream.loadFailed'));
    }
  }, [loadHistory, loadConfig, loadPhysio, t]);

  // 首次加载：agent 列表与全量刷新（并行）
  useEffect(() => {
    void (async () => {
      setInitialLoading(true);
      await Promise.all([loadAgents(), refresh()]);
      setInitialLoading(false);
    })();
  }, [loadAgents, refresh]);

  // 切换 agent 后按新 agent_id 重新拉取历史
  const handleAgentChange = (nextAgentId: string) => {
    setAgentId(nextAgentId);
    setView(null);
    setArchiveOpen(false);
    setRecallOnly(false);
    setInterjectText('');
    setBusy(null);
  };

  /** 通用动作包装：加锁 → 执行 → 失败归一化提示 */
  const runAction = async (action: BusyAction, fn: () => Promise<void>) => {
    if (busy) return;
    setBusy(action);
    setError('');
    try {
      await fn();
    } catch (err) {
      setError(describeError(err, t('management.dream.actionFailed')));
    } finally {
      setBusy(null);
    }
  };

  const handleStart = () =>
    void runAction('start', async () => {
      const next = await dreamApi.startSession(mode, agentId);
      setView(next);
      setArchiveOpen(false);
      setInterjectText('');
      await loadHistory();
    });

  const handleSend = (content: string) =>
    void runAction(content.trim() === '' ? 'continue' : 'message', async () => {
      if (!view) return;
      const next = await dreamApi.sendMessage(view.session.id, content, agentId);
      setView(next);
      setInterjectText('');
      await loadHistory();
    });

  const handleWake = () =>
    void runAction('wake', async () => {
      if (!view) return;
      const next = await dreamApi.wake(view.session.id, agentId);
      setView(next);
      setArchiveOpen(false);
      await loadHistory();
    });

  const handleOpenSession = (sessionId: string) =>
    void runAction('open', async () => {
      const next = await dreamApi.getSession(sessionId, agentId);
      if (!next) {
        setError(t('management.dream.loadFailed'));
        return;
      }
      setView(next);
      setArchiveOpen(false);
    });

  /** 回到入睡面板（无梦「再来一晚」/ 结束一场梦后重新开始） */
  const handleReset = () => {
    setView(null);
    setArchiveOpen(false);
    setInterjectText('');
  };

  const updateConfigDraft = (patch: Partial<DreamTalkConfig>) => {
    setConfigDraft((prev) => (prev ? { ...prev, ...patch } : prev));
    setConfigSaved(false);
  };

  const handleSaveConfig = () =>
    void runAction('save-config', async () => {
      if (!configDraft) return;
      const next = await dreamApi.updateConfig(configDraft);
      setConfigDraft(next);
      setConfigSaved(true);
    });

  const handleSavePhysio = () =>
    void runAction('save-physio', async () => {
      const next = await physioApi.updateConfig({ enabled: physioEnabled });
      setPhysioConfig(next);
      setPhysioSaved(true);
    });

  // ── 视图判定 ──
  const healthDisabled = health !== null && health.enabled === false;
  const isDreamless = !!view && view.session.mode === 'dreamless' && view.session.status === 'ended';
  const isWaking = !!view && view.session.status === 'ended' && view.session.mode !== 'dreamless';
  const isDreaming = !!view && view.session.status === 'active' && view.session.mode !== 'dreamless';

  const selectClass =
    'rounded-lg border border-[var(--glass-border)] bg-[rgba(255,255,255,0.06)] px-3 py-2 text-sm text-[var(--text-primary)] focus:border-[rgba(255,183,225,0.4)] focus:outline-none';

  /** 醒来视图的数据来源：优先 recall，回退会话摘要字段 */
  const wakeRecall = view?.recall ?? null;
  const wakeTitle = wakeRecall?.title || view?.session.title || '';
  const wakeSummary = wakeRecall?.summary || view?.session.summary || '';
  const wakeResidue = wakeRecall?.emotion_residue ?? view?.session.emotion_residue;
  const wakeMode = wakeRecall?.mode ?? view?.session.mode;

  return (
    <div className="mx-auto flex h-full max-w-6xl flex-col gap-4 overflow-y-auto pr-1">
      {/* 标题区 + agent 选择 + 刷新 */}
      <div className="flex shrink-0 flex-wrap items-center justify-between gap-3">
        <div className="min-w-0">
          <h1 className="flex items-center gap-2 text-lg font-semibold text-[var(--text-primary)]">
            <Moon className="h-5 w-5 text-[var(--color-primary)]" />
            {t('management.dream.title')}
          </h1>
          <p className="mt-1 text-sm text-muted-foreground">{t('management.dream.subtitle')}</p>
        </div>
        <div className="flex flex-wrap items-center gap-2">
          <span className="text-sm text-[var(--text-secondary)]">
            {t('management.dream.agent')}
          </span>
          <select
            aria-label={t('management.dream.agent')}
            value={agentId}
            onChange={(event) => handleAgentChange(event.target.value)}
            className={selectClass}
          >
            <option value="default">{t('management.dream.agentDefault')}</option>
            {agents
              .filter((agent) => agent.id !== 'default')
              .map((agent) => (
                <option key={agent.id} value={agent.id}>
                  {agent.name || agent.id}
                </option>
              ))}
          </select>
          <Button
            variant="secondary"
            size="sm"
            icon={<RefreshCw className="h-4 w-4" />}
            onClick={() => void refresh()}
          >
            {t('management.dream.refresh')}
          </Button>
        </div>
      </div>

      {agentsError && (
        <div
          role="alert"
          className="shrink-0 rounded-lg border border-red-500/30 bg-red-500/10 px-4 py-2 text-xs text-red-400"
        >
          {agentsError}
        </div>
      )}
      {error && (
        <div
          role="alert"
          className="shrink-0 rounded-lg border border-red-500/30 bg-red-500/10 px-4 py-2 text-xs text-red-400"
        >
          {error}
        </div>
      )}

      {/* 服务状态条 */}
      <div className="flex shrink-0 flex-wrap items-center gap-3 text-xs text-muted-foreground">
        <Badge variant={health?.enabled ? 'success' : 'default'} size="sm">
          {health
            ? health.enabled
              ? t('management.dream.health.enabled')
              : t('management.dream.health.disabled')
            : t('management.dream.emptyValue')}
        </Badge>
        <span>
          {t('management.dream.health.contract')}：
          {health?.contract_version ?? t('management.dream.emptyValue')}
        </span>
        <span>
          {t('management.dream.health.sessions')}：
          {health?.sessions ?? t('management.dream.emptyValue')}
        </span>
      </div>

      <div className="grid gap-4 xl:grid-cols-[minmax(0,1fr)_300px]">
        {/* 主区：入睡 / 梦境 / 醒来 / 无梦 + 设置 + 生理信号 */}
        <div className="space-y-4">
          <Card>
            <CardBody className="space-y-4">
              {initialLoading ? (
                <p className="py-6 text-center text-sm text-muted-foreground">
                  {t('common.loading')}
                </p>
              ) : !view ? (
                /* ── 入睡面板 ── */
                <div className="space-y-4">
                  <h2 className="flex items-center gap-2 text-base font-semibold">
                    <Play className="h-4 w-4 text-[var(--color-primary)]" />
                    {t('management.dream.sleep.title')}
                  </h2>
                  <p className="rounded-lg bg-[rgba(255,255,255,0.04)] p-3 text-xs leading-relaxed text-muted-foreground">
                    {t('management.dream.sleep.hint')}
                  </p>
                  <div className="space-y-2">
                    <p className="text-xs text-muted-foreground">
                      {t('management.dream.sleep.modeLabel')}
                    </p>
                    <div className="flex flex-wrap gap-2">
                      {DREAM_MODES.map((item) => (
                        <button
                          key={item}
                          type="button"
                          onClick={() => setMode(item)}
                          className={cn(
                            'rounded-lg border px-3 py-1.5 text-xs transition-colors',
                            mode === item
                              ? 'border-[var(--color-accent)] bg-[rgba(255,183,225,0.18)] text-[var(--text-primary)]'
                              : 'border-[var(--glass-border)] text-muted-foreground hover:bg-[rgba(255,255,255,0.06)]',
                          )}
                        >
                          {t(`management.dream.mode.${item}`)}
                        </button>
                      ))}
                    </div>
                  </div>
                  <Button
                    icon={<Moon className="h-4 w-4" />}
                    loading={busy === 'start'}
                    disabled={healthDisabled || !!busy}
                    onClick={handleStart}
                  >
                    {t('management.dream.sleep.start')}
                  </Button>
                  {healthDisabled && (
                    <p className="text-xs text-amber-500">{t('management.dream.health.disabledHint')}</p>
                  )}
                </div>
              ) : isDreamless ? (
                /* ── 无梦视图 ── */
                <div className="space-y-4 py-6 text-center">
                  <Moon className="mx-auto h-8 w-8 text-muted-foreground" />
                  <h2 className="text-base font-semibold">{t('management.dream.dreamless.title')}</h2>
                  <p className="text-xs text-muted-foreground">
                    {t('management.dream.dreamless.reason')}：{view.session.mode_reason}
                  </p>
                  <Button variant="secondary" icon={<Moon className="h-4 w-4" />} onClick={handleReset}>
                    {t('management.dream.dreamless.again')}
                  </Button>
                </div>
              ) : isWaking ? (
                /* ── 醒来视图：默认只展示摘要与情绪残留 ── */
                <div className="space-y-4">
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <h2 className="flex items-center gap-2 text-base font-semibold">
                      <Sunrise className="h-4 w-4 text-[var(--color-primary)]" />
                      {t('management.dream.wake.title')}
                    </h2>
                    {wakeMode && (
                      <Badge variant={MODE_VARIANTS[wakeMode]} size="sm">
                        {t(`management.dream.mode.${wakeMode}`)}
                      </Badge>
                    )}
                  </div>
                  <div className="rounded-lg bg-[rgba(255,255,255,0.04)] p-4">
                    <p className="text-lg font-semibold">
                      {wakeTitle || t('management.dream.history.untitled')}
                    </p>
                    <p className="mt-2 whitespace-pre-wrap text-sm leading-relaxed text-muted-foreground">
                      {wakeSummary || t('management.dream.emptyValue')}
                    </p>
                  </div>
                  {wakeResidue && (
                    <div className="grid grid-cols-2 gap-3">
                      <div className="rounded-lg bg-[rgba(255,255,255,0.04)] p-3">
                        <p className="text-[10px] text-muted-foreground">
                          {t('management.dream.wake.valence')}
                        </p>
                        <p className="mt-0.5 text-sm font-medium tabular-nums">
                          {wakeResidue.valence.toFixed(2)}
                        </p>
                      </div>
                      <div className="rounded-lg bg-[rgba(255,255,255,0.04)] p-3">
                        <p className="text-[10px] text-muted-foreground">
                          {t('management.dream.wake.arousal')}
                        </p>
                        <p className="mt-0.5 text-sm font-medium tabular-nums">
                          {wakeResidue.arousal.toFixed(2)}
                        </p>
                      </div>
                    </div>
                  )}
                  <p className="text-xs text-muted-foreground">
                    {t('management.dream.wake.archiveHint')}
                  </p>
                  <div className="flex flex-wrap gap-2">
                    <Button
                      variant="secondary"
                      size="sm"
                      icon={<Archive className="h-4 w-4" />}
                      onClick={() => setArchiveOpen((prev) => !prev)}
                    >
                      {archiveOpen
                        ? t('management.dream.wake.closeArchive')
                        : t('management.dream.wake.openArchive')}
                    </Button>
                    <Button variant="ghost" size="sm" icon={<Moon className="h-4 w-4" />} onClick={handleReset}>
                      {t('management.dream.wake.again')}
                    </Button>
                  </div>
                  {archiveOpen && (
                    <div className="space-y-2">
                      {view.turns.length === 0 ? (
                        <p className="text-center text-xs text-muted-foreground">
                          {t('management.dream.dream.emptyTurns')}
                        </p>
                      ) : (
                        view.turns.map((turn) => (
                          <TurnBubble key={turn.id || turn.seq} turn={turn} />
                        ))
                      )}
                    </div>
                  )}
                </div>
              ) : isDreaming ? (
                /* ── 梦境视图 ── */
                <div className="space-y-4">
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <div className="flex flex-wrap items-center gap-2">
                      <Badge variant={MODE_VARIANTS[view.session.mode]} size="sm">
                        {t(`management.dream.mode.${view.session.mode}`)}
                      </Badge>
                      <span className="text-xs text-muted-foreground">
                        {t('management.dream.dream.turnCount', { count: view.turns.length })}
                      </span>
                    </div>
                    <Button
                      variant="secondary"
                      size="sm"
                      icon={<Sunrise className="h-4 w-4" />}
                      loading={busy === 'wake'}
                      disabled={!!busy}
                      onClick={handleWake}
                    >
                      {t('management.dream.dream.wake')}
                    </Button>
                  </div>
                  {view.session.mode_reason && (
                    <p className="text-xs text-muted-foreground">
                      {t('management.dream.dream.modeReason')}：{view.session.mode_reason}
                    </p>
                  )}
                  <div className="space-y-2">
                    {view.turns.length === 0 ? (
                      <p className="py-4 text-center text-xs text-muted-foreground">
                        {t('management.dream.dream.emptyTurns')}
                      </p>
                    ) : (
                      view.turns.map((turn) => <TurnBubble key={turn.id || turn.seq} turn={turn} />)
                    )}
                  </div>
                  <div className="flex flex-col gap-2 sm:flex-row sm:items-center">
                    <Input
                      value={interjectText}
                      onChange={(event) => setInterjectText(event.target.value)}
                      placeholder={t('management.dream.dream.interjectPlaceholder')}
                      className="flex-1"
                    />
                    <div className="flex shrink-0 gap-2">
                      <Button
                        variant="secondary"
                        size="sm"
                        icon={<Send className="h-4 w-4" />}
                        loading={busy === 'message'}
                        disabled={!!busy}
                        onClick={() => handleSend(interjectText)}
                      >
                        {t('management.dream.dream.interject')}
                      </Button>
                      <Button
                        size="sm"
                        icon={<Play className="h-4 w-4" />}
                        loading={busy === 'continue'}
                        disabled={!!busy}
                        onClick={() => handleSend('')}
                      >
                        {t('management.dream.dream.continue')}
                      </Button>
                    </div>
                  </div>
                </div>
              ) : null}
            </CardBody>
          </Card>

          {/* ── 设置区 ── */}
          <Card>
            <CardBody className="space-y-3">
              <div className="flex flex-wrap items-center justify-between gap-2">
                <h2 className="text-sm font-semibold">{t('management.dream.config.title')}</h2>
                <div className="flex items-center gap-2">
                  {configSaved && (
                    <span className="text-xs text-emerald-500">{t('management.dream.config.saved')}</span>
                  )}
                  <Button
                    size="sm"
                    icon={<Save className="h-4 w-4" />}
                    loading={busy === 'save-config'}
                    disabled={!configDraft || !!busy}
                    onClick={handleSaveConfig}
                  >
                    {t('management.dream.config.save')}
                  </Button>
                </div>
              </div>
              {!configDraft ? (
                <p className="text-xs text-muted-foreground">
                  {t('management.dream.config.loadFailed')}
                </p>
              ) : (
                <div className="grid gap-3 sm:grid-cols-2 lg:grid-cols-3">
                  <Input
                    label={t('management.dream.config.maxRounds')}
                    type="number"
                    min={1}
                    value={String(configDraft.max_rounds)}
                    onChange={(event) => updateConfigDraft({ max_rounds: toNumber(event.target.value) })}
                  />
                  <Input
                    label={t('management.dream.config.contextTurns')}
                    type="number"
                    min={2}
                    value={String(configDraft.context_turns)}
                    onChange={(event) =>
                      updateConfigDraft({ context_turns: toNumber(event.target.value) })
                    }
                  />
                  <Input
                    label={t('management.dream.config.directorTemperature')}
                    type="number"
                    step={0.05}
                    min={0}
                    max={2}
                    value={String(configDraft.director_temperature)}
                    onChange={(event) =>
                      updateConfigDraft({ director_temperature: toNumber(event.target.value) })
                    }
                  />
                  <Input
                    label={t('management.dream.config.dreamerTemperature')}
                    type="number"
                    step={0.05}
                    min={0}
                    max={2}
                    value={String(configDraft.dreamer_temperature)}
                    onChange={(event) =>
                      updateConfigDraft({ dreamer_temperature: toNumber(event.target.value) })
                    }
                  />
                  <Input
                    label={t('management.dream.config.wildDirectorTemperature')}
                    type="number"
                    step={0.05}
                    min={0}
                    max={2}
                    value={String(configDraft.wild_director_temperature)}
                    onChange={(event) =>
                      updateConfigDraft({ wild_director_temperature: toNumber(event.target.value) })
                    }
                  />
                  <Input
                    label={t('management.dream.config.wildDreamerTemperature')}
                    type="number"
                    step={0.05}
                    min={0}
                    max={2}
                    value={String(configDraft.wild_dreamer_temperature)}
                    onChange={(event) =>
                      updateConfigDraft({ wild_dreamer_temperature: toNumber(event.target.value) })
                    }
                  />
                  <Input
                    label={t('management.dream.config.modeWeights')}
                    value={configDraft.mode_weights}
                    onChange={(event) => updateConfigDraft({ mode_weights: event.target.value })}
                  />
                </div>
              )}
            </CardBody>
          </Card>

          {/* ── 旧版生理信号折叠区（physioApi 仅用于此处，physio.ts 保留） ── */}
          <details className="glass-panel px-4 py-3">
            <summary className="flex cursor-pointer flex-wrap items-center gap-2 text-sm font-semibold">
              <HeartPulse className="h-4 w-4 text-[var(--color-primary)]" />
              {t('management.dream.physio.title')}
              <Badge variant={physioEnabled ? 'success' : 'default'} size="sm">
                {physioEnabled
                  ? t('management.dream.physio.enabled')
                  : t('management.dream.physio.disabled')}
              </Badge>
            </summary>
            <div className="mt-3 space-y-3">
              <p className="text-xs text-muted-foreground">
                {t('management.dream.physio.status')}：
                {physioStatus && physioStatus.status !== 'disabled'
                  ? physioStatus.status
                  : t('management.dream.physio.disabled')}
                {physioConfig?.device_name_hint
                  ? ` · ${physioConfig.device_name_hint}`
                  : ''}
              </p>
              <label className="flex items-center gap-2 text-xs text-muted-foreground">
                <input
                  type="checkbox"
                  checked={physioEnabled}
                  onChange={(event) => {
                    setPhysioEnabled(event.target.checked);
                    setPhysioSaved(false);
                  }}
                  className="h-4 w-4 accent-pink-500"
                />
                {t('management.dream.physio.enable')}
              </label>
              <div className="flex items-center gap-2">
                {physioSaved && (
                  <span className="text-xs text-emerald-500">{t('management.dream.physio.saved')}</span>
                )}
                <Button
                  variant="secondary"
                  size="sm"
                  icon={<Save className="h-4 w-4" />}
                  loading={busy === 'save-physio'}
                  disabled={!!busy}
                  onClick={handleSavePhysio}
                >
                  {t('management.dream.physio.save')}
                </Button>
              </div>
            </div>
          </details>
        </div>

        {/* ── 历史侧栏 ── */}
        <aside className="space-y-3">
          <Card>
            <CardBody className="space-y-3">
              <div className="flex flex-wrap items-center justify-between gap-2">
                <h2 className="text-sm font-semibold">{t('management.dream.history.title')}</h2>
                <Button variant="ghost" size="sm" onClick={() => setRecallOnly((prev) => !prev)}>
                  {recallOnly
                    ? t('management.dream.history.showSessions')
                    : t('management.dream.history.onlyRecalls')}
                </Button>
              </div>

              {recallOnly ? (
                recalls.length === 0 ? (
                  <p className="py-4 text-center text-xs text-muted-foreground">
                    {t('management.dream.history.recallsEmpty')}
                  </p>
                ) : (
                  <ul className="space-y-2">
                    {recalls.map((recallItem) => (
                      <li key={recallItem.session_id}>
                        <button
                          type="button"
                          onClick={() => handleOpenSession(recallItem.session_id)}
                          className="w-full rounded-lg border border-[var(--glass-border)]/60 p-2 text-left transition-colors hover:bg-[rgba(255,255,255,0.06)]"
                        >
                          <p className="truncate text-xs font-medium">
                            {recallItem.title || t('management.dream.history.untitled')}
                          </p>
                          <p className="mt-1 line-clamp-2 text-[10px] leading-relaxed text-muted-foreground">
                            {recallItem.summary || t('management.dream.emptyValue')}
                          </p>
                        </button>
                      </li>
                    ))}
                  </ul>
                )
              ) : sessions.length === 0 ? (
                <p className="py-4 text-center text-xs text-muted-foreground">
                  {t('management.dream.history.empty')}
                </p>
              ) : (
                <ul className="space-y-2">
                  {sessions.map((sessionItem) => (
                    <li key={sessionItem.id}>
                      <button
                        type="button"
                        onClick={() => handleOpenSession(sessionItem.id)}
                        className={cn(
                          'w-full rounded-lg border p-2 text-left transition-colors hover:bg-[rgba(255,255,255,0.06)]',
                          view?.session.id === sessionItem.id
                            ? 'border-[var(--color-accent)] bg-[rgba(255,183,225,0.12)]'
                            : 'border-[var(--glass-border)]/60',
                        )}
                      >
                        <div className="flex items-center justify-between gap-2">
                          <span className="truncate text-xs font-medium">
                            {sessionItem.title || t(`management.dream.mode.${sessionItem.mode}`)}
                          </span>
                          <Badge
                            variant={sessionItem.status === 'active' ? 'success' : 'secondary'}
                            size="sm"
                          >
                            {t(`management.dream.history.${sessionItem.status}`)}
                          </Badge>
                        </div>
                        <p className="mt-1 text-[10px] text-muted-foreground">
                          {formatTime(sessionItem.created_at, t('management.dream.emptyValue'))} ·{' '}
                          {sessionItem.turn_count}
                        </p>
                        {sessionItem.summary && (
                          <p className="mt-1 line-clamp-2 text-[10px] leading-relaxed text-muted-foreground">
                            {sessionItem.summary}
                          </p>
                        )}
                      </button>
                    </li>
                  ))}
                </ul>
              )}
            </CardBody>
          </Card>

          {health === null && (
            <div className="flex items-start gap-2 rounded-lg border border-amber-500/30 bg-amber-500/10 px-3 py-2 text-[10px] text-amber-500">
              <AlertTriangle className="mt-0.5 h-3.5 w-3.5 shrink-0" />
              {t('management.dream.loadFailed')}
            </div>
          )}
        </aside>
      </div>
    </div>
  );
}
