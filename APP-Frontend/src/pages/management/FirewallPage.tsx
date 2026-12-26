/**
 * 防火墙管理页（spec harden-danmaku-firewall-honeybadger · Task 6）
 *
 * 四区块（后端端点见 CX-O-SERVER/server/api/routers/firewall.py）：
 * 1. 命中统计 — GET /api/firewall/stats；首屏拉取 + 30s 轮询 + `firewall_stats`
 *    事件增量合并（事件由 Task 3 的帧下发方以 window CustomEvent 投递，
 *    detail 支持 `{stats:{...}}` 或裸统计对象；事件缺失时轮询兜底，不阻塞首屏）。
 * 2. 审核策略 — 读 GET /api/config 的 `config.live.firewall` / `config.live.firewall_v3`，
 *    并与 GET /api/firewall/config（`config.effective` 运行期阈值 + legacy 段）、
 *    GET /api/firewall/v3/config 的默认值做键级合并（live 节优先，缺键用默认值补齐）；
 *    写 PUT /api/config `{section:'live', data:{firewall, firewall_v3}}`
 *    （后端 live 分支可写键为 danmaku/firewall/firewall_v3/vad，且整节替换 →
 *    提交前必须与已读原始节做键级合并，避免抹掉表单未呈现的键）。
 * 3. 黑名单 — GET/POST /api/firewall/blocklist、DELETE /api/firewall/blocklist/{user_id}；
 *    删除经 ui-v2 ConfirmDialog 二次确认。
 * 4. 拒绝内容 — GET /api/firewall/rejected?limit&offset（时间倒序分页）。
 *
 * 交互约束：所有写操作有 loading/禁用态；失败一律内联可见（并回滚表单到上次成功值），
 * 成功走页内提示条；空态与加载骨架齐备；配色只用主题 token 与既有语义类，不新增硬编码色值。
 * 页面标题由 ManagementLayout 顶栏按 `management.nav.firewall` 渲染，本页不重复 h1。
 */
import { useCallback, useEffect, useId, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import {
  Activity,
  Ban,
  RefreshCw,
  Save,
  ShieldAlert,
  ShieldCheck,
  Sparkles,
  Trash2,
} from 'lucide-react';
import type { LucideIcon } from 'lucide-react';
import { configApi } from '@/api/clients/config';
import type {
  FirewallBlockEntry,
  FirewallModerationMode,
  FirewallRejectedItem,
  FirewallStats,
} from '@/api/types';
import { Button, ConfirmDialog } from '@/components/ui-v2';
import { cn } from '@/lib/utils';

/** 统计轮询间隔（WS `firewall_stats` 事件不可用时的兜底） */
const STATS_POLL_MS = 30000;
/** 拒绝内容每页条数 */
const REJECTED_PAGE_SIZE = 20;
/** 页内提示条存活时长 */
const NOTICE_TTL_MS = 4000;

/** 统计字段缺省值（事件增量合并的基线） */
const EMPTY_STATS: FirewallStats = {
  allowed: 0,
  blocked: 0,
  suspect: 0,
  llm_timeout: 0,
  injection_detected: 0,
  blocklist_size: 0,
};

/** 命中原因里可本地化的类别键（后端 `_deny(category, ...)` 的 category） */
const KNOWN_REASONS = new Set([
  'rate_limit',
  'duplicate',
  'length',
  'pattern',
  'user',
  'suspect',
  'prompt_injection',
  'llm_timeout',
]);
const KNOWN_ACTIONS = new Set(['pass', 'drop', 'withdraw']);
const KNOWN_SOURCES = new Set(['live', 'platform', 'autonomy']);

interface RuleDraft {
  enabled: boolean;
  maxMessagesPerSecond: number;
  maxMessagesPerMinute: number;
  duplicateThreshold: number;
  /** 多行文本，提交时按行拆分为数组 */
  blockedPatterns: string;
}

interface LlmDraft {
  enabled: boolean;
  mode: FirewallModerationMode;
  model: string;
  endpoint: string;
  timeoutMs: number;
}

interface BadgerDraft {
  biteEnabled: boolean;
  canaryEnabled: boolean;
  suspectThreshold: number;
}

interface PolicyDraft {
  rules: RuleDraft;
  llm: LlmDraft;
  badger: BadgerDraft;
}

/** 内置默认值（对齐后端 FirewallConfig / firewall_v3 默认段，用于后端不可达时降级展示） */
const DEFAULT_POLICY: PolicyDraft = {
  rules: {
    enabled: true,
    maxMessagesPerSecond: 5,
    maxMessagesPerMinute: 100,
    duplicateThreshold: 3,
    blockedPatterns: '',
  },
  llm: {
    enabled: true,
    mode: 'main_llm',
    model: 'qwen2.5:1.5b',
    endpoint: 'http://localhost:11434',
    timeoutMs: 5000,
  },
  badger: {
    biteEnabled: true,
    canaryEnabled: true,
    suspectThreshold: 3,
  },
};

// ── 纯函数工具（仅本页使用） ──

/** 安全取字典：非对象（含数组/null）一律视为空字典 */
function asRecord(value: unknown): Record<string, unknown> {
  return value && typeof value === 'object' && !Array.isArray(value)
    ? (value as Record<string, unknown>)
    : {};
}

function pickNumber(value: unknown, fallback: number): number {
  return typeof value === 'number' && Number.isFinite(value) ? value : fallback;
}

function pickBoolean(value: unknown, fallback: boolean): boolean {
  return typeof value === 'boolean' ? value : fallback;
}

function pickString(value: unknown, fallback: string): string {
  return typeof value === 'string' ? value : fallback;
}

/** 多行文本 → 数组（去空白行） */
function splitPatterns(text: string): string[] {
  return text
    .split('\n')
    .map((line) => line.trim())
    .filter((line) => line !== '');
}

/** 统一错误文案：优先归一化错误信息，兜底 i18n 文案 */
function describeError(error: unknown, fallbackText: string): string {
  return error instanceof Error && error.message ? error.message : fallbackText;
}

/** 秒级时间戳 → 本地时间；非法值回退占位 */
function formatTimestamp(ts: number): string {
  if (!Number.isFinite(ts) || ts <= 0) return '-';
  const parsed = new Date(ts * 1000);
  return Number.isNaN(parsed.getTime()) ? '-' : parsed.toLocaleString();
}

/** 把后端的 firewall_v3 默认值与已保存值做两级合并（interrupt.independent_llm 需再深一层） */
function mergeFirewallV3(
  base: Record<string, unknown>,
  override: Record<string, unknown>,
): Record<string, unknown> {
  const merged: Record<string, unknown> = { ...base, ...override };
  for (const key of ['interrupt', 'bite', 'canary', 'suspect']) {
    if (base[key] === undefined && override[key] === undefined) continue;
    const section: Record<string, unknown> = {
      ...asRecord(base[key]),
      ...asRecord(override[key]),
    };
    if (key === 'interrupt') {
      section.independent_llm = {
        ...asRecord(asRecord(base.interrupt).independent_llm),
        ...asRecord(asRecord(override.interrupt).independent_llm),
      };
    }
    merged[key] = section;
  }
  return merged;
}

/**
 * `GET /api/firewall/config` → 规则段默认值基线。
 *
 * 限频/去重/长度阈值的运行期真值在 `config.effective`（后端 FirewallService 快照），
 * 其余 legacy 段（llm/blocking/decision）直接回显；两段合并作为缺键补齐基线。
 */
function deriveFirewallDefaults(rawFirewallConfig: unknown): Record<string, unknown> {
  const config = asRecord(asRecord(rawFirewallConfig).config);
  return { ...asRecord(config.effective), ...config };
}

/** 运行时配置 → 表单草稿 */function derivePolicy(
  rulesRaw: Record<string, unknown>,
  v3Raw: Record<string, unknown>,
): PolicyDraft {
  const interrupt = asRecord(v3Raw.interrupt);
  const independent = asRecord(interrupt.independent_llm);
  const patterns = Array.isArray(rulesRaw.blocked_patterns)
    ? rulesRaw.blocked_patterns.filter((p): p is string => typeof p === 'string')
    : [];
  const mode = pickString(interrupt.mode, DEFAULT_POLICY.llm.mode);
  return {
    rules: {
      enabled: pickBoolean(rulesRaw.enabled, DEFAULT_POLICY.rules.enabled),
      maxMessagesPerSecond: pickNumber(
        rulesRaw.max_messages_per_second,
        DEFAULT_POLICY.rules.maxMessagesPerSecond,
      ),
      maxMessagesPerMinute: pickNumber(
        rulesRaw.max_messages_per_minute,
        DEFAULT_POLICY.rules.maxMessagesPerMinute,
      ),
      duplicateThreshold: pickNumber(
        rulesRaw.duplicate_threshold,
        DEFAULT_POLICY.rules.duplicateThreshold,
      ),
      blockedPatterns: patterns.join('\n'),
    },
    llm: {
      enabled: pickBoolean(interrupt.enabled, DEFAULT_POLICY.llm.enabled),
      mode: mode === 'independent_llm' ? 'independent_llm' : 'main_llm',
      model: pickString(independent.model, DEFAULT_POLICY.llm.model),
      endpoint: pickString(independent.endpoint, DEFAULT_POLICY.llm.endpoint),
      timeoutMs: pickNumber(
        interrupt.timeout_ms,
        pickNumber(independent.timeout_ms, DEFAULT_POLICY.llm.timeoutMs),
      ),
    },
    badger: {
      biteEnabled: pickBoolean(asRecord(v3Raw.bite).enabled, DEFAULT_POLICY.badger.biteEnabled),
      canaryEnabled: pickBoolean(
        asRecord(v3Raw.canary).enabled,
        DEFAULT_POLICY.badger.canaryEnabled,
      ),
      suspectThreshold: pickNumber(
        asRecord(v3Raw.suspect).threshold,
        DEFAULT_POLICY.badger.suspectThreshold,
      ),
    },
  };
}

/** 表单草稿 + 已读原始节 → PUT /api/config 的 data 载荷（整节替换下必须保留未呈现键） */
function buildPolicyPayload(
  draft: PolicyDraft,
  rulesRaw: Record<string, unknown>,
  v3Raw: Record<string, unknown>,
): { firewall: Record<string, unknown>; firewall_v3: Record<string, unknown> } {
  const interruptRaw = asRecord(v3Raw.interrupt);
  return {
    firewall: {
      ...rulesRaw,
      enabled: draft.rules.enabled,
      max_messages_per_second: draft.rules.maxMessagesPerSecond,
      max_messages_per_minute: draft.rules.maxMessagesPerMinute,
      duplicate_threshold: draft.rules.duplicateThreshold,
      blocked_patterns: splitPatterns(draft.rules.blockedPatterns),
    },
    firewall_v3: {
      ...v3Raw,
      interrupt: {
        ...interruptRaw,
        enabled: draft.llm.enabled,
        mode: draft.llm.mode,
        timeout_ms: draft.llm.timeoutMs,
        independent_llm: {
          ...asRecord(interruptRaw.independent_llm),
          enabled: draft.llm.mode === 'independent_llm',
          model: draft.llm.model,
          endpoint: draft.llm.endpoint,
        },
      },
      bite: { ...asRecord(v3Raw.bite), enabled: draft.badger.biteEnabled },
      canary: { ...asRecord(v3Raw.canary), enabled: draft.badger.canaryEnabled },
      suspect: { ...asRecord(v3Raw.suspect), threshold: draft.badger.suspectThreshold },
    },
  };
}

/** 从 `firewall_stats` 事件 detail 中提取统计对象（兼容 {stats} 包装与裸对象） */
function extractStatsPatch(detail: unknown): Record<string, unknown> {
  const record = asRecord(detail);
  return asRecord(record.stats ?? record);
}

/**
 * 审核降级判定：读 `llm_degraded ?? degraded`（stats 内优先，其次帧顶层）。
 *
 * 后端两处口径并存——`firewall_stats` 帧的 `stats.llm_degraded` 与
 * `/api/firewall/stats` 顶层的 `degraded`；布尔与计数（`> 0`）两种形态等价。
 * 字段完全缺失返回 `null`（调用方据此保持既有值，不被缺字段的事件清零）。
 */
function readDegradedFlag(source: unknown): boolean | null {
  const record = asRecord(source);
  const stats = asRecord(record.stats ?? record);
  const raw = stats.llm_degraded ?? stats.degraded ?? record.llm_degraded ?? record.degraded;
  if (typeof raw === 'boolean') return raw;
  if (typeof raw === 'number' && Number.isFinite(raw)) return raw > 0;
  return null;
}

// ── 通用小部件（沿用同目录管理页的玻璃质感与 token 口径） ──

function Panel(props: { icon: LucideIcon; title: string; desc: string; children: React.ReactNode }) {
  const Icon = props.icon;
  return (
    <section className="glass-panel p-5">
      <h2 className="mb-1 flex items-center gap-2 text-base font-semibold">
        <Icon className="h-4 w-4 text-primary" />
        {props.title}
      </h2>
      <p className="mb-4 text-xs text-muted-foreground">{props.desc}</p>
      <div className="space-y-2">{props.children}</div>
    </section>
  );
}

function Row(props: { label: string; desc?: string; htmlFor?: string; children: React.ReactNode }) {
  return (
    <div className="flex items-center justify-between gap-4 rounded-lg border border-[var(--glass-border)] bg-[rgba(255,255,255,0.04)] px-3 py-2">
      <div className="min-w-0">
        {props.htmlFor ? (
          <label htmlFor={props.htmlFor} className="block text-sm">
            {props.label}
          </label>
        ) : (
          <p className="text-sm">{props.label}</p>
        )}
        {props.desc && <p className="text-xs text-muted-foreground">{props.desc}</p>}
      </div>
      <div className="flex shrink-0 items-center gap-2">{props.children}</div>
    </div>
  );
}

function Toggle(props: { checked: boolean; onChange: (v: boolean) => void; label: string }) {
  return (
    <button
      type="button"
      role="switch"
      aria-checked={props.checked}
      aria-label={props.label}
      onClick={() => props.onChange(!props.checked)}
      className={cn(
        'relative h-6 w-11 rounded-full transition-colors duration-fast',
        props.checked ? 'bg-primary' : 'bg-[rgba(255,255,255,0.12)]',
      )}
    >
      <span
        className={cn(
          'absolute top-0.5 h-5 w-5 rounded-full bg-white transition-[left] duration-fast',
          props.checked ? 'left-[1.375rem]' : 'left-0.5',
        )}
      />
    </button>
  );
}

function NumberField(props: {
  label: string;
  value: number;
  step?: number;
  min?: number;
  onChange: (v: number) => void;
}) {
  const fieldId = useId();
  return (
    <Row label={props.label} htmlFor={fieldId}>
      <input
        id={fieldId}
        type="number"
        aria-label={props.label}
        value={String(props.value)}
        step={props.step ?? 1}
        min={props.min}
        onChange={(e) => {
          const next = Number(e.target.value);
          props.onChange(Number.isFinite(next) ? next : 0);
        }}
        className="w-24 rounded-lg border border-[var(--glass-border)] bg-[rgba(255,255,255,0.06)] px-2 py-1 text-right text-sm tabular-nums focus:border-[rgba(255,183,225,0.4)] focus:outline-none"
      />
    </Row>
  );
}

function TextField(props: {
  label: string;
  value: string;
  placeholder?: string;
  onChange: (v: string) => void;
}) {
  const fieldId = useId();
  return (
    <Row label={props.label} htmlFor={fieldId}>
      <input
        id={fieldId}
        type="text"
        aria-label={props.label}
        value={props.value}
        placeholder={props.placeholder}
        onChange={(e) => props.onChange(e.target.value)}
        className="w-60 rounded-lg border border-[var(--glass-border)] bg-[rgba(255,255,255,0.06)] px-2 py-1 text-sm placeholder:text-[rgba(255,255,255,0.3)] focus:border-[rgba(255,183,225,0.4)] focus:outline-none"
      />
    </Row>
  );
}

function SkeletonRows(props: { testId: string; rows?: number }) {
  return (
    <div className="space-y-2" data-testid={props.testId}>
      {Array.from({ length: props.rows ?? 3 }).map((_, index) => (
        <div
          key={index}
          className="h-9 animate-pulse rounded-lg bg-[rgba(255,255,255,0.06)]"
        />
      ))}
    </div>
  );
}

function EmptyState(props: { title: string; hint: string; testId?: string }) {
  return (
    <div
      className="rounded-lg border border-dashed border-[var(--glass-border)] px-3 py-6 text-center"
      data-testid={props.testId}
    >
      <p className="text-sm text-muted-foreground">{props.title}</p>
      <p className="mt-1 text-xs text-muted-foreground">{props.hint}</p>
    </div>
  );
}

function InlineError(props: { text: string; testId?: string }) {
  return (
    <p
      role="alert"
      data-testid={props.testId}
      className="flex items-center gap-1.5 text-xs text-red-400"
    >
      <ShieldAlert className="h-3.5 w-3.5" />
      {props.text}
    </p>
  );
}

function StatCard(props: {
  label: string;
  value: number | string;
  testId: string;
  accent?: boolean;
}) {
  return (
    <div
      className={cn(
        'rounded-lg border border-[var(--glass-border)] bg-[rgba(255,255,255,0.04)] px-3 py-2',
        props.accent && 'border-primary/30 bg-primary/10',
      )}
    >
      <p className="text-xs text-muted-foreground">{props.label}</p>
      <p className="mt-0.5 text-lg font-semibold tabular-nums" data-testid={props.testId}>
        {props.value}
      </p>
    </div>
  );
}

// ── 页面 ──

export default function FirewallPage() {
  const { t } = useTranslation();

  // 统计
  const [stats, setStats] = useState<FirewallStats | null>(null);
  /** 审核降级态（`llm_degraded ?? degraded`；HTTP 快照与 `firewall_stats` 事件双数据源） */
  const [degraded, setDegraded] = useState(false);
  const [statsLoading, setStatsLoading] = useState(true);
  const [statsError, setStatsError] = useState<string | null>(null);

  // 策略
  const [policy, setPolicy] = useState<PolicyDraft>(DEFAULT_POLICY);
  /** 上次加载/保存成功的表单快照：保存失败时回滚到此值 */
  const [savedPolicy, setSavedPolicy] = useState<PolicyDraft>(DEFAULT_POLICY);
  const [rulesRaw, setRulesRaw] = useState<Record<string, unknown>>({});
  const [v3Raw, setV3Raw] = useState<Record<string, unknown>>({});
  const [policyLoading, setPolicyLoading] = useState(true);
  const [policyError, setPolicyError] = useState<string | null>(null);
  const [saving, setSaving] = useState(false);

  // 黑名单
  const [blocks, setBlocks] = useState<FirewallBlockEntry[]>([]);
  const [blockLoading, setBlockLoading] = useState(true);
  const [blockError, setBlockError] = useState<string | null>(null);
  const [addUserId, setAddUserId] = useState('');
  const [addReason, setAddReason] = useState('');
  const [addDuration, setAddDuration] = useState('');
  const [adding, setAdding] = useState(false);
  const [removeTarget, setRemoveTarget] = useState<FirewallBlockEntry | null>(null);
  const [removing, setRemoving] = useState(false);

  // 拒绝内容
  const [rejected, setRejected] = useState<FirewallRejectedItem[]>([]);
  const [rejectedTotal, setRejectedTotal] = useState(0);
  const [rejectedOffset, setRejectedOffset] = useState(0);
  const [rejectedLoading, setRejectedLoading] = useState(true);
  const [rejectedError, setRejectedError] = useState<string | null>(null);

  // 页内提示条（成功反馈）
  const [notice, setNotice] = useState<string | null>(null);
  const noticeTimer = useRef<ReturnType<typeof setTimeout> | null>(null);
  const showNotice = useCallback((text: string) => {
    setNotice(text);
    if (noticeTimer.current !== null) clearTimeout(noticeTimer.current);
    noticeTimer.current = setTimeout(() => {
      noticeTimer.current = null;
      setNotice(null);
    }, NOTICE_TTL_MS);
  }, []);
  useEffect(
    () => () => {
      if (noticeTimer.current !== null) clearTimeout(noticeTimer.current);
    },
    [],
  );

  // ── 加载：统计 ──
  const loadStats = useCallback(
    async (silent = false) => {
      if (!silent) setStatsLoading(true);
      try {
        const next = await configApi.getFirewallStats();
        setStats(next);
        // 降级标志不在 FirewallStats 契约字段内（后端附加），按同一口径宽松读取
        setDegraded(readDegradedFlag(next) ?? false);
        setStatsError(null);
      } catch (err) {
        setStatsError(describeError(err, t('management.firewall.stats.loadFailed')));
      } finally {
        if (!silent) setStatsLoading(false);
      }
    },
    [t],
  );

  // ── 加载：策略 ──
  const loadPolicy = useCallback(async () => {
    setPolicyLoading(true);
    try {
      // 三条读取链并行：/api/config 的运行期节 + 两个默认值端点（任一失败只影响其基线作用）
      const [rawConfig, rawFirewallConfig, rawV3Config] = await Promise.all([
        configApi.getConfig().catch(() => null),
        configApi.getFirewallConfig().catch(() => null),
        configApi.getFirewallV3Config().catch(() => null),
      ]);
      const live = asRecord(asRecord(rawConfig).config).live;
      const savedRules = asRecord(asRecord(live).firewall);
      const savedV3 = asRecord(asRecord(live).firewall_v3);
      // 键级合并：运行期真值（/api/config 的 live 节）优先，缺键用默认值端点补齐
      const mergedRules = { ...deriveFirewallDefaults(rawFirewallConfig), ...savedRules };
      const mergedV3 = mergeFirewallV3(asRecord(asRecord(rawV3Config).config), savedV3);
      const next = derivePolicy(mergedRules, mergedV3);
      // 提交基线保留 live 节原始内容，避免把默认值端点的 effective 段回写进配置
      setRulesRaw(savedRules);
      setV3Raw(mergedV3);
      setPolicy(next);
      setSavedPolicy(next);
      // 三条读取链全失败 → 明确提示当前显示的是内置默认值（不静默假成功）
      setPolicyError(
        rawConfig === null && rawFirewallConfig === null && rawV3Config === null
          ? t('management.firewall.policy.loadFailed')
          : null,
      );
    } catch (err) {
      setPolicyError(describeError(err, t('management.firewall.policy.loadFailed')));
    } finally {
      setPolicyLoading(false);
    }
  }, [t]);

  // ── 加载：黑名单 ──
  const loadBlocks = useCallback(async () => {
    setBlockLoading(true);
    try {
      const items = await configApi.listFirewallBlocks();
      setBlocks(items);
      setBlockError(null);
    } catch (err) {
      setBlockError(describeError(err, t('management.firewall.blocklist.loadFailed')));
    } finally {
      setBlockLoading(false);
    }
  }, [t]);

  // ── 加载：拒绝内容 ──
  const loadRejected = useCallback(
    async (offset: number) => {
      setRejectedLoading(true);
      try {
        const page = await configApi.getFirewallRejected({
          limit: REJECTED_PAGE_SIZE,
          offset,
        });
        setRejected(page.items);
        setRejectedTotal(page.total);
        setRejectedError(null);
      } catch (err) {
        setRejectedError(describeError(err, t('management.firewall.rejected.loadFailed')));
      } finally {
        setRejectedLoading(false);
      }
    },
    [t],
  );

  // 首屏各区块并行拉取（互不阻塞，任一失败只影响该区块）
  useEffect(() => {
    void loadPolicy();
  }, [loadPolicy]);
  useEffect(() => {
    void loadBlocks();
  }, [loadBlocks]);
  useEffect(() => {
    void loadRejected(rejectedOffset);
  }, [loadRejected, rejectedOffset]);
  useEffect(() => {
    void loadStats();
    const timer = setInterval(() => void loadStats(true), STATS_POLL_MS);
    return () => clearInterval(timer);
  }, [loadStats]);

  // `firewall_stats` 事件：就地合并计数（不重取、不整页闪烁）
  useEffect(() => {
    const onFirewallStats = (event: Event) => {
      const detail = (event as CustomEvent<unknown>).detail;
      const patch = extractStatsPatch(detail);
      // 降级态：字段缺失时保持原值（不被无该字段的事件清零）
      const nextDegraded = readDegradedFlag(detail);
      if (nextDegraded !== null) setDegraded(nextDegraded);
      if (Object.keys(patch).length === 0) return;
      setStats((prev) => {
        const base = prev ?? EMPTY_STATS;
        return {
          ...base,
          allowed: pickNumber(patch.allowed, base.allowed),
          blocked: pickNumber(patch.blocked, base.blocked),
          suspect: pickNumber(patch.suspect, base.suspect),
          llm_timeout: pickNumber(patch.llm_timeout, base.llm_timeout),
          injection_detected: pickNumber(patch.injection_detected, base.injection_detected),
          blocklist_size: pickNumber(patch.blocklist_size, base.blocklist_size),
        };
      });
    };
    window.addEventListener('firewall_stats', onFirewallStats as EventListener);
    return () =>
      window.removeEventListener('firewall_stats', onFirewallStats as EventListener);
  }, []);

  const refreshing = policyLoading || statsLoading || blockLoading || rejectedLoading;

  const refreshAll = () => {
    void loadPolicy();
    void loadStats();
    void loadBlocks();
    void loadRejected(rejectedOffset);
  };

  // ── 保存策略 ──
  const handleSavePolicy = async () => {
    if (saving) return;
    setSaving(true);
    setPolicyError(null);
    try {
      await configApi.updateConfig('live', buildPolicyPayload(policy, rulesRaw, v3Raw));
      setSavedPolicy(policy);
      showNotice(t('management.firewall.policy.saved'));
      void loadStats(true);
    } catch (err) {
      // 失败回滚到上次成功值，并把原因内联展示（不静默吞掉）
      setPolicy(savedPolicy);
      setPolicyError(describeError(err, t('management.firewall.policy.saveFailed')));
    } finally {
      setSaving(false);
    }
  };

  // ── 新增黑名单 ──
  const handleAddBlock = async () => {
    const userId = addUserId.trim();
    if (!userId || adding) return;
    setAdding(true);
    setBlockError(null);
    try {
      const durationText = addDuration.trim();
      const parsedDuration = durationText === '' ? null : Number(durationText);
      await configApi.addFirewallBlock({
        user_id: userId,
        reason: addReason.trim(),
        duration_sec:
          parsedDuration !== null && Number.isFinite(parsedDuration) && parsedDuration > 0
            ? Math.floor(parsedDuration)
            : null,
      });
      setAddUserId('');
      setAddReason('');
      setAddDuration('');
      await loadBlocks();
      showNotice(t('management.firewall.blocklist.added'));
      void loadStats(true);
    } catch (err) {
      setBlockError(describeError(err, t('management.firewall.blocklist.addFailed')));
    } finally {
      setAdding(false);
    }
  };

  // ── 解除封禁（二次确认后执行） ──
  const handleRemoveBlock = async () => {
    const target = removeTarget;
    if (!target || removing) return;
    setRemoving(true);
    setBlockError(null);
    try {
      await configApi.removeFirewallBlock(target.user_id);
      setRemoveTarget(null);
      await loadBlocks();
      showNotice(t('management.firewall.blocklist.removed'));
      void loadStats(true);
    } catch (err) {
      // 失败：关闭确认框、保留列表原行、内联提示原因
      setRemoveTarget(null);
      setBlockError(describeError(err, t('management.firewall.blocklist.removeFailed')));
    } finally {
      setRemoving(false);
    }
  };

  const reasonLabel = (reason: string): string => {
    if (KNOWN_REASONS.has(reason)) return t(`firewall.reason.${reason}`);
    return reason || t('firewall.reason.unknown');
  };
  const actionLabel = (action: string): string => {
    if (KNOWN_ACTIONS.has(action)) return t(`firewall.action.${action}`);
    return action || '-';
  };
  const sourceLabel = (source: string): string => {
    if (KNOWN_SOURCES.has(source)) return t(`firewall.source.${source}`);
    return source || '-';
  };

  const modeOptions: Array<{ value: FirewallModerationMode; label: string }> = [
    { value: 'main_llm', label: t('management.firewall.policy.llmModeMain') },
    { value: 'independent_llm', label: t('management.firewall.policy.llmModeIndependent') },
  ];

  const shownStats = stats ?? EMPTY_STATS;
  const pageFrom = rejectedTotal === 0 ? 0 : rejectedOffset + 1;
  const pageTo = rejectedOffset + rejected.length;
  const canPrev = rejectedOffset > 0;
  const canNext = rejectedOffset + REJECTED_PAGE_SIZE < rejectedTotal;

  return (
    <div className="space-y-4">
      {/* 页头：副标题 + 全量刷新（标题由布局顶栏渲染） */}
      <div className="flex items-center justify-between gap-4">
        <p className="text-xs text-muted-foreground">{t('management.firewall.subtitle')}</p>
        <Button
          type="button"
          variant="secondary"
          size="sm"
          loading={refreshing}
          icon={<RefreshCw className="h-3.5 w-3.5" />}
          onClick={refreshAll}
        >
          {refreshing ? t('management.firewall.refreshing') : t('management.firewall.refresh')}
        </Button>
      </div>

      {/* 成功提示条 */}
      {notice && (
        <div
          role="status"
          data-testid="firewall-notice"
          className="rounded-lg border border-primary/30 bg-primary/10 px-3 py-2 text-xs text-primary"
        >
          {notice}
        </div>
      )}

      {/* ── 区块 1：命中统计 ── */}
      <Panel
        icon={Activity}
        title={t('management.firewall.stats.title')}
        desc={t('management.firewall.stats.desc')}
      >
        {statsLoading && !stats ? (
          <SkeletonRows testId="firewall-stats-skeleton" rows={2} />
        ) : (
          <div className="grid grid-cols-2 gap-2 sm:grid-cols-3 lg:grid-cols-4">
            <StatCard
              label={t('management.firewall.stats.allowed')}
              value={shownStats.allowed}
              testId="firewall-stat-allowed"
            />
            <StatCard
              label={t('management.firewall.stats.blocked')}
              value={shownStats.blocked}
              testId="firewall-stat-blocked"
              accent
            />
            <StatCard
              label={t('management.firewall.stats.suspect')}
              value={shownStats.suspect}
              testId="firewall-stat-suspect"
            />
            <StatCard
              label={t('management.firewall.stats.llmTimeout')}
              value={shownStats.llm_timeout}
              testId="firewall-stat-llm_timeout"
            />
            <StatCard
              label={t('management.firewall.stats.injection')}
              value={shownStats.injection_detected}
              testId="firewall-stat-injection_detected"
            />
            <StatCard
              label={t('management.firewall.stats.blocklist')}
              value={shownStats.blocklist_size}
              testId="firewall-stat-blocklist_size"
            />
            {/* 审核降级：读 llm_degraded ?? degraded ?? false，与弹幕页「审核降级中」同口径 */}
            <StatCard
              label={t('management.firewall.stats.degraded')}
              value={
                degraded
                  ? t('management.firewall.stats.degradedYes')
                  : t('management.firewall.stats.degradedNo')
              }
              testId="firewall-stat-degraded"
              accent={degraded}
            />
          </div>
        )}
        {statsError && (
          <InlineError text={statsError} testId="firewall-stats-error" />
        )}
      </Panel>

      {/* ── 区块 2：审核策略 ── */}
      <Panel
        icon={ShieldCheck}
        title={t('management.firewall.policy.title')}
        desc={t('management.firewall.policy.desc')}
      >
        {policyLoading ? (
          <SkeletonRows testId="firewall-policy-skeleton" rows={3} />
        ) : (
          <>
            <div className="space-y-2 rounded-lg border border-[var(--glass-border)] bg-[rgba(255,255,255,0.02)] p-3">
              <h3 className="text-xs font-medium text-muted-foreground">
                {t('management.firewall.policy.rulesTitle')}
              </h3>
              <Row
                label={t('management.firewall.policy.enabled')}
                desc={t('management.firewall.policy.rulesDesc')}
              >
                <Toggle
                  label={t('management.firewall.policy.enabled')}
                  checked={policy.rules.enabled}
                  onChange={(v) =>
                    setPolicy((prev) => ({ ...prev, rules: { ...prev.rules, enabled: v } }))
                  }
                />
              </Row>
              <NumberField
                label={t('management.firewall.policy.maxPerSecond')}
                value={policy.rules.maxMessagesPerSecond}
                min={0}
                onChange={(v) =>
                  setPolicy((prev) => ({
                    ...prev,
                    rules: { ...prev.rules, maxMessagesPerSecond: v },
                  }))
                }
              />
              <NumberField
                label={t('management.firewall.policy.maxPerMinute')}
                value={policy.rules.maxMessagesPerMinute}
                min={0}
                onChange={(v) =>
                  setPolicy((prev) => ({
                    ...prev,
                    rules: { ...prev.rules, maxMessagesPerMinute: v },
                  }))
                }
              />
              <NumberField
                label={t('management.firewall.policy.duplicateThreshold')}
                value={policy.rules.duplicateThreshold}
                min={0}
                onChange={(v) =>
                  setPolicy((prev) => ({
                    ...prev,
                    rules: { ...prev.rules, duplicateThreshold: v },
                  }))
                }
              />
              <div className="rounded-lg border border-[var(--glass-border)] bg-[rgba(255,255,255,0.04)] px-3 py-2">
                <label
                  htmlFor="firewall-blocked-patterns"
                  className="mb-1 block text-sm text-[var(--text-primary)]"
                >
                  {t('management.firewall.policy.blockedPatterns')}
                </label>
                <textarea
                  id="firewall-blocked-patterns"
                  aria-label={t('management.firewall.policy.blockedPatterns')}
                  value={policy.rules.blockedPatterns}
                  onChange={(e) =>
                    setPolicy((prev) => ({
                      ...prev,
                      rules: { ...prev.rules, blockedPatterns: e.target.value },
                    }))
                  }
                  rows={4}
                  className="w-full rounded-lg border border-[var(--glass-border)] bg-[rgba(255,255,255,0.06)] px-2 py-1 font-mono text-xs focus:border-[rgba(255,183,225,0.4)] focus:outline-none"
                />
                <p className="mt-1 text-xs text-muted-foreground">
                  {t('management.firewall.policy.blockedPatternsHint')}
                </p>
              </div>
            </div>

            <div className="space-y-2 rounded-lg border border-[var(--glass-border)] bg-[rgba(255,255,255,0.02)] p-3">
              <h3 className="text-xs font-medium text-muted-foreground">
                {t('management.firewall.policy.llmTitle')}
              </h3>
              <Row
                label={t('management.firewall.policy.llmEnabled')}
                desc={t('management.firewall.policy.llmDesc')}
              >
                <Toggle
                  label={t('management.firewall.policy.llmEnabled')}
                  checked={policy.llm.enabled}
                  onChange={(v) =>
                    setPolicy((prev) => ({ ...prev, llm: { ...prev.llm, enabled: v } }))
                  }
                />
              </Row>
              <Row label={t('management.firewall.policy.llmMode')} htmlFor="firewall-llm-mode">
                <select
                  id="firewall-llm-mode"
                  aria-label={t('management.firewall.policy.llmMode')}
                  value={policy.llm.mode}
                  onChange={(e) =>
                    setPolicy((prev) => ({
                      ...prev,
                      llm: {
                        ...prev.llm,
                        mode: e.target.value === 'independent_llm' ? 'independent_llm' : 'main_llm',
                      },
                    }))
                  }
                  className="w-44 rounded-lg border border-[var(--glass-border)] bg-[rgba(255,255,255,0.06)] px-2 py-1 text-sm focus:border-[rgba(255,183,225,0.4)] focus:outline-none"
                >
                  {modeOptions.map((opt) => (
                    <option key={opt.value} value={opt.value}>
                      {opt.label}
                    </option>
                  ))}
                </select>
              </Row>
              <TextField
                label={t('management.firewall.policy.llmModel')}
                value={policy.llm.model}
                onChange={(v) =>
                  setPolicy((prev) => ({ ...prev, llm: { ...prev.llm, model: v } }))
                }
              />
              <TextField
                label={t('management.firewall.policy.llmEndpoint')}
                value={policy.llm.endpoint}
                onChange={(v) =>
                  setPolicy((prev) => ({ ...prev, llm: { ...prev.llm, endpoint: v } }))
                }
              />
              <NumberField
                label={t('management.firewall.policy.llmTimeout')}
                value={policy.llm.timeoutMs}
                step={100}
                min={0}
                onChange={(v) =>
                  setPolicy((prev) => ({ ...prev, llm: { ...prev.llm, timeoutMs: v } }))
                }
              />
            </div>

            <div className="space-y-2 rounded-lg border border-[var(--glass-border)] bg-[rgba(255,255,255,0.02)] p-3">
              <h3 className="text-xs font-medium text-muted-foreground">
                {t('management.firewall.policy.badgerTitle')}
              </h3>
              <Row
                label={t('management.firewall.policy.biteEnabled')}
                desc={t('management.firewall.policy.badgerDesc')}
              >
                <Toggle
                  label={t('management.firewall.policy.biteEnabled')}
                  checked={policy.badger.biteEnabled}
                  onChange={(v) =>
                    setPolicy((prev) => ({
                      ...prev,
                      badger: { ...prev.badger, biteEnabled: v },
                    }))
                  }
                />
              </Row>
              <Row label={t('management.firewall.policy.canaryEnabled')}>
                <Toggle
                  label={t('management.firewall.policy.canaryEnabled')}
                  checked={policy.badger.canaryEnabled}
                  onChange={(v) =>
                    setPolicy((prev) => ({
                      ...prev,
                      badger: { ...prev.badger, canaryEnabled: v },
                    }))
                  }
                />
              </Row>
              <NumberField
                label={t('management.firewall.policy.suspectThreshold')}
                value={policy.badger.suspectThreshold}
                min={0}
                onChange={(v) =>
                  setPolicy((prev) => ({
                    ...prev,
                    badger: { ...prev.badger, suspectThreshold: v },
                  }))
                }
              />
            </div>
          </>
        )}

        {policyError && <InlineError text={policyError} testId="firewall-policy-error" />}

        <div className="flex items-center gap-2 pt-1">
          <Button
            type="button"
            size="sm"
            loading={saving}
            disabled={saving || policyLoading}
            icon={<Save className="h-3.5 w-3.5" />}
            onClick={() => void handleSavePolicy()}
          >
            {saving
              ? t('management.firewall.policy.saving')
              : t('management.firewall.policy.save')}
          </Button>
        </div>
      </Panel>

      {/* ── 区块 3：黑名单 ── */}
      <Panel
        icon={Ban}
        title={t('management.firewall.blocklist.title')}
        desc={t('management.firewall.blocklist.desc')}
      >
        <div className="grid grid-cols-1 gap-2 rounded-lg border border-[var(--glass-border)] bg-[rgba(255,255,255,0.02)] p-3 sm:grid-cols-2 lg:grid-cols-4">
          <div>
            <label
              htmlFor="firewall-block-user"
              className="mb-1 block text-xs text-muted-foreground"
            >
              {t('management.firewall.blocklist.userId')}
            </label>
            <input
              id="firewall-block-user"
              aria-label={t('management.firewall.blocklist.userId')}
              value={addUserId}
              placeholder={t('management.firewall.blocklist.userIdPlaceholder')}
              onChange={(e) => setAddUserId(e.target.value)}
              className="w-full rounded-lg border border-[var(--glass-border)] bg-[rgba(255,255,255,0.06)] px-2 py-1 text-sm placeholder:text-[rgba(255,255,255,0.3)] focus:border-[rgba(255,183,225,0.4)] focus:outline-none"
            />
          </div>
          <div>
            <label
              htmlFor="firewall-block-reason"
              className="mb-1 block text-xs text-muted-foreground"
            >
              {t('management.firewall.blocklist.reason')}
            </label>
            <input
              id="firewall-block-reason"
              aria-label={t('management.firewall.blocklist.reason')}
              value={addReason}
              placeholder={t('management.firewall.blocklist.reasonPlaceholder')}
              onChange={(e) => setAddReason(e.target.value)}
              className="w-full rounded-lg border border-[var(--glass-border)] bg-[rgba(255,255,255,0.06)] px-2 py-1 text-sm placeholder:text-[rgba(255,255,255,0.3)] focus:border-[rgba(255,183,225,0.4)] focus:outline-none"
            />
          </div>
          <div>
            <label
              htmlFor="firewall-block-duration"
              className="mb-1 block text-xs text-muted-foreground"
            >
              {t('management.firewall.blocklist.duration')}
            </label>
            <input
              id="firewall-block-duration"
              type="number"
              min={0}
              aria-label={t('management.firewall.blocklist.duration')}
              value={addDuration}
              placeholder={t('management.firewall.blocklist.durationPlaceholder')}
              onChange={(e) => setAddDuration(e.target.value)}
              className="w-full rounded-lg border border-[var(--glass-border)] bg-[rgba(255,255,255,0.06)] px-2 py-1 text-sm tabular-nums placeholder:text-[rgba(255,255,255,0.3)] focus:border-[rgba(255,183,225,0.4)] focus:outline-none"
            />
          </div>
          <div className="flex items-end">
            <Button
              type="button"
              size="sm"
              loading={adding}
              disabled={adding || addUserId.trim() === ''}
              onClick={() => void handleAddBlock()}
            >
              {adding
                ? t('management.firewall.blocklist.adding')
                : t('management.firewall.blocklist.add')}
            </Button>
          </div>
        </div>

        {blockError && <InlineError text={blockError} testId="firewall-blocklist-error" />}

        {blockLoading && blocks.length === 0 ? (
          <SkeletonRows testId="firewall-blocklist-skeleton" rows={2} />
        ) : blocks.length === 0 ? (
          <EmptyState
            testId="firewall-blocklist-empty"
            title={t('management.firewall.blocklist.empty')}
            hint={t('management.firewall.blocklist.emptyHint')}
          />
        ) : (
          <div className="overflow-x-auto rounded-lg border border-[var(--glass-border)]">
            <table className="w-full text-left text-xs">
              <thead className="bg-[rgba(255,255,255,0.04)] text-muted-foreground">
                <tr>
                  <th scope="col" className="px-3 py-2 font-medium">
                    {t('management.firewall.blocklist.colUser')}
                  </th>
                  <th scope="col" className="px-3 py-2 font-medium">
                    {t('management.firewall.blocklist.colReason')}
                  </th>
                  <th scope="col" className="px-3 py-2 font-medium">
                    {t('management.firewall.blocklist.colExpires')}
                  </th>
                  <th scope="col" className="px-3 py-2 text-right font-medium">
                    {t('management.firewall.blocklist.colActions')}
                  </th>
                </tr>
              </thead>
              <tbody>
                {blocks.map((entry) => (
                  <tr
                    key={entry.user_id}
                    className="border-t border-[var(--glass-border)]"
                  >
                    <td className="px-3 py-2 font-mono">{entry.user_id}</td>
                    <td className="px-3 py-2 text-muted-foreground">{entry.reason || '-'}</td>
                    <td className="px-3 py-2 text-muted-foreground">
                      {entry.expires_at === null || entry.expires_at === undefined
                        ? t('management.firewall.blocklist.permanent')
                        : formatTimestamp(entry.expires_at)}
                    </td>
                    <td className="px-3 py-2 text-right">
                      <button
                        type="button"
                        aria-label={`${t('management.firewall.blocklist.remove')} ${entry.user_id}`}
                        disabled={removing}
                        onClick={() => setRemoveTarget(entry)}
                        className="inline-flex items-center gap-1 rounded-lg border border-red-500/30 bg-red-500/10 px-2 py-0.5 text-xs text-red-400 transition-opacity hover:opacity-85 disabled:opacity-50"
                      >
                        <Trash2 className="h-3 w-3" />
                        {t('management.firewall.blocklist.remove')}
                      </button>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </Panel>

      {/* ── 区块 4：拒绝内容 ── */}
      <Panel
        icon={Sparkles}
        title={t('management.firewall.rejected.title')}
        desc={t('management.firewall.rejected.desc')}
      >
        {rejectedLoading ? (
          <SkeletonRows testId="firewall-rejected-skeleton" rows={3} />
        ) : rejected.length === 0 ? (
          <EmptyState
            testId="firewall-rejected-empty"
            title={t('management.firewall.rejected.empty')}
            hint={t('management.firewall.rejected.emptyHint')}
          />
        ) : (
          <div className="overflow-x-auto rounded-lg border border-[var(--glass-border)]">
            <table className="w-full text-left text-xs">
              <thead className="bg-[rgba(255,255,255,0.04)] text-muted-foreground">
                <tr>
                  <th scope="col" className="px-3 py-2 font-medium">
                    {t('management.firewall.rejected.colTime')}
                  </th>
                  <th scope="col" className="px-3 py-2 font-medium">
                    {t('management.firewall.rejected.colSource')}
                  </th>
                  <th scope="col" className="px-3 py-2 font-medium">
                    {t('management.firewall.rejected.colUser')}
                  </th>
                  <th scope="col" className="px-3 py-2 font-medium">
                    {t('management.firewall.rejected.colContent')}
                  </th>
                  <th scope="col" className="px-3 py-2 font-medium">
                    {t('management.firewall.rejected.colReason')}
                  </th>
                  <th scope="col" className="px-3 py-2 font-medium">
                    {t('management.firewall.rejected.colAction')}
                  </th>
                </tr>
              </thead>
              <tbody>
                {rejected.map((item, index) => (
                  <tr
                    key={item.msg_id || `${item.ts}-${index}`}
                    className="border-t border-[var(--glass-border)]"
                  >
                    <td className="whitespace-nowrap px-3 py-2 text-muted-foreground">
                      {formatTimestamp(item.ts)}
                    </td>
                    <td className="px-3 py-2 text-muted-foreground">
                      {sourceLabel(item.source)}
                    </td>
                    <td className="px-3 py-2 font-mono">{item.username || item.user_id || '-'}</td>
                    <td className="max-w-[22rem] truncate px-3 py-2" title={item.content}>
                      {item.content}
                    </td>
                    <td className="px-3 py-2 text-muted-foreground">{reasonLabel(item.reason)}</td>
                    <td className="px-3 py-2 text-muted-foreground">{actionLabel(item.action)}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}

        {rejectedError && <InlineError text={rejectedError} testId="firewall-rejected-error" />}

        <div className="flex items-center justify-between gap-2 pt-1">
          <span className="text-xs tabular-nums text-muted-foreground">
            {t('management.firewall.rejected.range', {
              from: pageFrom,
              to: pageTo,
              total: rejectedTotal,
            })}
          </span>
          <div className="flex items-center gap-2">
            <Button
              type="button"
              variant="secondary"
              size="sm"
              disabled={!canPrev || rejectedLoading}
              onClick={() => setRejectedOffset((prev) => Math.max(0, prev - REJECTED_PAGE_SIZE))}
            >
              {t('management.firewall.rejected.prev')}
            </Button>
            <Button
              type="button"
              variant="secondary"
              size="sm"
              disabled={!canNext || rejectedLoading}
              onClick={() => setRejectedOffset((prev) => prev + REJECTED_PAGE_SIZE)}
            >
              {t('management.firewall.rejected.next')}
            </Button>
          </div>
        </div>
      </Panel>

      {/* 解除封禁二次确认（复用 ui-v2 ConfirmDialog，失败不静默） */}
      <ConfirmDialog
        open={removeTarget !== null}
        tone="danger"
        loading={removing}
        title={t('management.firewall.blocklist.removeConfirmTitle')}
        description={t('management.firewall.blocklist.removeConfirmDesc')}
        confirmLabel={t('management.firewall.blocklist.removeConfirm')}
        cancelLabel={t('common.cancel')}
        onConfirm={() => void handleRemoveBlock()}
        onCancel={() => {
          if (!removing) setRemoveTarget(null);
        }}
      />
    </div>
  );
}
