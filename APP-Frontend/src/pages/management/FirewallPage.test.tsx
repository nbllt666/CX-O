import { describe, it, expect, beforeAll, beforeEach, afterEach, vi } from 'vitest';
import { render, screen, fireEvent, cleanup, act, waitFor } from '@testing-library/react';
import FirewallPage from './FirewallPage';
import i18n from '../../i18n';
import zhCN from '../../i18n/locales/zh-CN.json';
import enUS from '../../i18n/locales/en-US.json';
import { configApi } from '@/api/clients/config';
import type { FirewallBlockEntry, FirewallStats } from '@/api/types';

/**
 * FirewallPage（harden-danmaku-firewall-honeybadger Task 6）单测。
 *
 * 覆盖 checklist G1a（保存请求与响应接口级断言）/ G2（黑名单 loading·二次确认·失败回滚）/
 * G3（统计与拒绝内容渲染·空态·骨架·firewall_stats 事件驱动刷新）/ G4（i18n 键集合一致）。
 * 全部接口走 config.ts 打桩，不发真实网络；真实行为变化（G1b）移交 Task 9.3b。
 */
vi.mock('@/api/clients/config', () => ({
  configApi: {
    getConfig: vi.fn(),
    getFirewallConfig: vi.fn(),
    getFirewallV3Config: vi.fn(),
    updateConfig: vi.fn(),
    getFirewallStats: vi.fn(),
    listFirewallBlocks: vi.fn(),
    addFirewallBlock: vi.fn(),
    removeFirewallBlock: vi.fn(),
    getFirewallRejected: vi.fn(),
  },
}));

const mocked = vi.mocked(configApi);

const STATS: FirewallStats = {
  allowed: 12,
  blocked: 3,
  suspect: 1,
  llm_timeout: 2,
  injection_detected: 1,
  blocklist_size: 4,
};

const BLOCK: FirewallBlockEntry = {
  user_id: 'u1',
  reason: 'spam',
  expires_at: null,
  created_at: 1_700_000_000,
};

const REJECTED_ITEM = {
  ts: 1_700_000_100,
  source: 'live',
  user_id: 'u9',
  username: '观众九',
  content: '坏弹幕原文',
  reason: 'pattern',
  decision: 'block',
  risk: 100,
  action: 'drop',
  msg_id: 'm-1',
};

/** 契约形状：GET /api/config 的 live 节 + GET /api/firewall/v3/config 默认段 */
function installLoadedMocks() {
  mocked.getConfig.mockResolvedValue({
    status: 'success',
    config: {
      live: {
        firewall: {
          enabled: true,
          max_messages_per_second: 5,
          max_messages_per_minute: 100,
          duplicate_threshold: 3,
          duplicate_window_seconds: 30,
          blocked_patterns: ['bad\\s+word'],
        },
        firewall_v3: {
          interrupt: { enabled: true, mode: 'main_llm', rules: { auto_reply_on_interrupt: true } },
        },
      },
    },
  });
  mocked.getFirewallV3Config.mockResolvedValue({
    status: 'success',
    config: {
      interrupt: {
        enabled: true,
        mode: 'main_llm',
        timeout_ms: 5000,
        independent_llm: { model: 'qwen2.5:1.5b', endpoint: 'http://localhost:11434' },
      },
    },
  });
  mocked.getFirewallConfig.mockResolvedValue({
    status: 'success',
    config: {
      llm: { default_model: 'qwen2.5:latest' },
      effective: {
        enabled: true,
        max_messages_per_second: 9,
        max_messages_per_minute: 42,
        duplicate_threshold: 7,
        duplicate_window_seconds: 11,
      },
    },
  });
  mocked.getFirewallStats.mockResolvedValue(STATS);
  mocked.listFirewallBlocks.mockResolvedValue([]);
  mocked.getFirewallRejected.mockResolvedValue({ items: [], total: 0 });
  mocked.updateConfig.mockResolvedValue(undefined);
  mocked.removeFirewallBlock.mockResolvedValue(undefined);
}

/** 等待策略区渲染完成（骨架消失） */
async function waitForPolicyLoaded() {
  return screen.findByLabelText('每秒上限');
}

describe('FirewallPage 防火墙管理页', () => {
  beforeAll(async () => {
    await i18n.changeLanguage('zh-CN');
  });

  beforeEach(() => {
    installLoadedMocks();
  });

  afterEach(() => {
    cleanup(); // vitest globals:false，RTL 自动清理不生效，需显式卸载
    vi.clearAllMocks();
  });

  it('渲染四区块并按接口回显策略，保存请求载荷形状符合后端 live 分支', async () => {
    render(<FirewallPage />);

    expect(await screen.findByRole('heading', { name: '命中统计' })).toBeInTheDocument();
    expect(screen.getByRole('heading', { name: '审核策略' })).toBeInTheDocument();
    expect(screen.getByRole('heading', { name: '黑名单' })).toBeInTheDocument();
    expect(screen.getByRole('heading', { name: '拒绝内容' })).toBeInTheDocument();

    const perSecond = await waitForPolicyLoaded();
    expect(perSecond).toHaveValue(5);
    expect(screen.getByLabelText('拦截正则（每行一条）')).toHaveValue('bad\\s+word');

    // 改动：关规则防火墙 / 每秒 7 / 切独立模型 + 模型名与地址 / 超时 2500 / 关金丝雀 / 正则多行
    fireEvent.click(screen.getByRole('switch', { name: '启用规则防火墙' }));
    fireEvent.change(perSecond, { target: { value: '7' } });
    fireEvent.change(screen.getByLabelText('审核模式'), { target: { value: 'independent_llm' } });
    fireEvent.change(screen.getByLabelText('独立模型名'), { target: { value: 'guard:latest' } });
    fireEvent.change(screen.getByLabelText('独立模型地址'), {
      target: { value: 'http://guard:11434' },
    });
    fireEvent.change(screen.getByLabelText('审核超时（毫秒）'), { target: { value: '2500' } });
    fireEvent.click(screen.getByRole('switch', { name: '启用金丝雀哨兵' }));
    fireEvent.change(screen.getByLabelText('拦截正则（每行一条）'), {
      target: { value: '  spam  \n\n;DROP TABLE  ' },
    });

    fireEvent.click(screen.getByRole('button', { name: '保存策略' }));

    await waitFor(() => expect(mocked.updateConfig).toHaveBeenCalledTimes(1));
    const [section, payload] = mocked.updateConfig.mock.calls[0];
    expect(section).toBe('live');

    const data = payload as {
      firewall: Record<string, unknown>;
      firewall_v3: Record<string, unknown>;
    };
    // 规则防火墙：平面键对齐 FirewallService.set_config，且保留表单未呈现的既有键
    expect(data.firewall).toEqual({
      enabled: false,
      max_messages_per_second: 7,
      max_messages_per_minute: 100,
      duplicate_threshold: 3,
      duplicate_window_seconds: 30,
      blocked_patterns: ['spam', ';DROP TABLE'],
    });
    // 模型审核 + 蜜獾：写入 services.firewall_v3（整节替换前已与原始节合并）
    expect(data.firewall_v3).toMatchObject({
      interrupt: {
        enabled: true,
        mode: 'independent_llm',
        timeout_ms: 2500,
        independent_llm: {
          enabled: true,
          model: 'guard:latest',
          endpoint: 'http://guard:11434',
        },
        rules: { auto_reply_on_interrupt: true },
      },
      bite: { enabled: true },
      canary: { enabled: false },
      suspect: { threshold: 3 },
    });

    expect(await screen.findByTestId('firewall-notice')).toHaveTextContent('策略已保存');
  });

  it('保存请求在途时按钮禁用，失败后回滚表单并内联报错', async () => {
    let resolveSave: () => void = () => {};
    mocked.updateConfig.mockImplementation(
      () =>
        new Promise<void>((resolve) => {
          resolveSave = () => resolve();
        }),
    );

    render(<FirewallPage />);
    const perSecond = await waitForPolicyLoaded();
    fireEvent.change(perSecond, { target: { value: '9' } });

    fireEvent.click(screen.getByRole('button', { name: '保存策略' }));

    // 请求在途：按钮进入 loading/禁用态，重复点击不再产生请求
    const savingButton = await screen.findByRole('button', { name: /保存中/ });
    expect(savingButton).toBeDisabled();
    fireEvent.click(savingButton);
    expect(mocked.updateConfig).toHaveBeenCalledTimes(1);

    await act(async () => {
      resolveSave();
    });
    expect(await screen.findByTestId('firewall-notice')).toHaveTextContent('策略已保存');

    // 第二次保存失败：回滚到上次成功值（9）之外的原值场景由下一次加载决定
    mocked.updateConfig.mockRejectedValueOnce(new Error('save-down'));
    fireEvent.change(await waitForPolicyLoaded(), { target: { value: '42' } });
    fireEvent.click(screen.getByRole('button', { name: '保存策略' }));
    expect(await screen.findByTestId('firewall-policy-error')).toHaveTextContent('save-down');
    // 回滚：表单回到上次成功保存的 9，而不是失败时的 42
    expect(screen.getByLabelText('每秒上限')).toHaveValue(9);
  });

  it('黑名单为空时展示空态，添加成功后列表出现该行', async () => {
    render(<FirewallPage />);

    expect(await screen.findByTestId('firewall-blocklist-empty')).toBeInTheDocument();
    const addButton = screen.getByRole('button', { name: '添加' });
    expect(addButton).toBeDisabled(); // user_id 必填

    fireEvent.change(screen.getByLabelText('用户标识'), { target: { value: 'u1' } });
    fireEvent.change(screen.getByLabelText('原因'), { target: { value: 'spam' } });
    expect(addButton).not.toBeDisabled();

    mocked.addFirewallBlock.mockResolvedValueOnce(BLOCK);
    mocked.listFirewallBlocks.mockResolvedValue([BLOCK]);

    fireEvent.click(addButton);

    await waitFor(() => expect(mocked.addFirewallBlock).toHaveBeenCalledTimes(1));
    expect(mocked.addFirewallBlock).toHaveBeenCalledWith({
      user_id: 'u1',
      reason: 'spam',
      duration_sec: null,
    });
    expect(await screen.findByText('u1')).toBeInTheDocument();
    expect(screen.getByTestId('firewall-notice')).toHaveTextContent('已加入黑名单');
    // 添加成功后输入清空，避免误加第二条
    expect(screen.getByLabelText('用户标识')).toHaveValue('');
  });

  it('删除黑名单必须先经二次确认，确认后才发请求并刷新列表', async () => {
    mocked.listFirewallBlocks.mockResolvedValueOnce([BLOCK]);
    render(<FirewallPage />);

    const removeButton = await screen.findByRole('button', { name: '解除 u1' });
    fireEvent.click(removeButton);

    // 确认框出现前不得发请求
    expect(await screen.findByRole('dialog')).toBeInTheDocument();
    expect(mocked.removeFirewallBlock).not.toHaveBeenCalled();

    mocked.listFirewallBlocks.mockResolvedValue([]);
    fireEvent.click(screen.getByRole('button', { name: '确认解除' }));

    await waitFor(() => expect(mocked.removeFirewallBlock).toHaveBeenCalledWith('u1'));
    await waitFor(() => expect(screen.getByTestId('firewall-blocklist-empty')).toBeInTheDocument());
    expect(screen.getByTestId('firewall-notice')).toHaveTextContent('已解除封禁');
  });

  it('删除失败时给出错误提示且原行保留', async () => {
    mocked.listFirewallBlocks.mockResolvedValueOnce([BLOCK]);
    mocked.removeFirewallBlock.mockRejectedValueOnce(new Error('remove-down'));
    render(<FirewallPage />);

    fireEvent.click(await screen.findByRole('button', { name: '解除 u1' }));
    fireEvent.click(await screen.findByRole('button', { name: '确认解除' }));

    expect(await screen.findByTestId('firewall-blocklist-error')).toHaveTextContent('remove-down');
    expect(screen.getByText('u1')).toBeInTheDocument();
    expect(mocked.listFirewallBlocks).toHaveBeenCalledTimes(1); // 失败不触发列表刷新
  });

  it('统计与拒绝内容按接口渲染，firewall_stats 事件就地刷新计数且不重取', async () => {
    mocked.getFirewallRejected.mockResolvedValue({ items: [REJECTED_ITEM], total: 1 });
    render(<FirewallPage />);

    await waitFor(() =>
      expect(screen.getByTestId('firewall-stat-allowed')).toHaveTextContent(/^12$/),
    );
    expect(screen.getByTestId('firewall-stat-blocked')).toHaveTextContent(/^3$/);
    expect(screen.getByTestId('firewall-stat-llm_timeout')).toHaveTextContent(/^2$/);
    expect(screen.getByTestId('firewall-stat-injection_detected')).toHaveTextContent(/^1$/);
    expect(screen.getByTestId('firewall-stat-blocklist_size')).toHaveTextContent(/^4$/);

    // 拒绝内容：原文 / 用户 / 本地化原因与动作
    expect(await screen.findByText('坏弹幕原文')).toBeInTheDocument();
    expect(screen.getByText('观众九')).toBeInTheDocument();
    expect(screen.getByText('命中正则')).toBeInTheDocument();
    expect(screen.getByText('丢弃')).toBeInTheDocument();
    expect(screen.getByText('直播弹幕')).toBeInTheDocument();

    const statsCalls = mocked.getFirewallStats.mock.calls.length;
    act(() => {
      window.dispatchEvent(
        new CustomEvent('firewall_stats', {
          detail: { stats: { allowed: 40, blocked: 8, blocklist_size: 6 } },
        }),
      );
    });

    expect(screen.getByTestId('firewall-stat-allowed')).toHaveTextContent(/^40$/);
    expect(screen.getByTestId('firewall-stat-blocked')).toHaveTextContent(/^8$/);
    expect(screen.getByTestId('firewall-stat-blocklist_size')).toHaveTextContent(/^6$/);
    // 未被事件覆盖的字段保持原值（增量合并，不是整表替换）
    expect(screen.getByTestId('firewall-stat-llm_timeout')).toHaveTextContent(/^2$/);
    expect(mocked.getFirewallStats.mock.calls.length).toBe(statsCalls);
  });

  it('首屏真实读取默认值端点：getFirewallConfig / getFirewallV3Config 被调用，live 节缺键用默认值兜底', async () => {
    // 运行期节只给部分键：每分钟上限 / 重复阈值缺失，需由默认值端点补齐
    mocked.getConfig.mockResolvedValue({
      status: 'success',
      config: {
        live: {
          firewall: { enabled: true, max_messages_per_second: 5, blocked_patterns: ['bad'] },
          firewall_v3: { bite: { enabled: false } },
        },
      },
    });
    mocked.getFirewallConfig.mockResolvedValue({
      status: 'success',
      config: {
        llm: { default_model: 'qwen2.5:latest' },
        effective: {
          enabled: true,
          max_messages_per_second: 9,
          max_messages_per_minute: 42,
          duplicate_threshold: 7,
          duplicate_window_seconds: 11,
        },
      },
    });
    mocked.getFirewallV3Config.mockResolvedValue({
      status: 'success',
      config: { interrupt: { enabled: true, mode: 'main_llm', timeout_ms: 3000 } },
    });

    render(<FirewallPage />);
    const perSecond = await waitForPolicyLoaded();

    // 两个默认值端点均被真实调用（不再是 0 调用方的死函数）
    expect(mocked.getFirewallConfig).toHaveBeenCalledTimes(1);
    expect(mocked.getFirewallV3Config).toHaveBeenCalledTimes(1);

    // 运行期真值优先（5），缺键取默认值端点（42 / 7 / 3000）
    expect(perSecond).toHaveValue(5);
    expect(screen.getByLabelText('每分钟上限')).toHaveValue(42);
    expect(screen.getByLabelText('重复阈值')).toHaveValue(7);
    expect(screen.getByLabelText('审核超时（毫秒）')).toHaveValue(3000);
    // 运行期节给出的 bite.enabled=false 覆盖默认值
    expect(screen.getByRole('switch', { name: '启用反击（回怼 + 撤回 + 拉黑）' })).toHaveAttribute(
      'aria-checked',
      'false',
    );
  });

  it('审核降级指标卡：firewall_stats 带 llm_degraded / degraded 为真时显示「是」', async () => {
    render(<FirewallPage />);

    await waitFor(() =>
      expect(screen.getByTestId('firewall-stat-allowed')).toHaveTextContent(/^12$/),
    );
    // 首屏 HTTP 快照无降级字段 → 否
    expect(screen.getByTestId('firewall-stat-degraded')).toHaveTextContent(/^否$/);

    act(() => {
      window.dispatchEvent(
        new CustomEvent('firewall_stats', {
          detail: { stats: { blocked: 1, llm_degraded: true } },
        }),
      );
    });
    expect(screen.getByTestId('firewall-stat-degraded')).toHaveTextContent(/^是$/);

    // 顶层 degraded 口径同样生效；显式 false 回落到「否」
    act(() => {
      window.dispatchEvent(
        new CustomEvent('firewall_stats', { detail: { stats: {}, degraded: false } }),
      );
    });
    expect(screen.getByTestId('firewall-stat-degraded')).toHaveTextContent(/^否$/);

    act(() => {
      window.dispatchEvent(new CustomEvent('firewall_stats', { detail: { degraded: true } }));
    });
    expect(screen.getByTestId('firewall-stat-degraded')).toHaveTextContent(/^是$/);
  });

  it('统计首屏展示加载骨架，接口返回后再渲染计数', async () => {    let resolveStats: (value: FirewallStats) => void = () => {};
    mocked.getFirewallStats.mockImplementation(
      () =>
        new Promise<FirewallStats>((resolve) => {
          resolveStats = resolve;
        }),
    );

    render(<FirewallPage />);
    expect(await screen.findByTestId('firewall-stats-skeleton')).toBeInTheDocument();

    await act(async () => {
      resolveStats(STATS);
    });
    await waitFor(() =>
      expect(screen.queryByTestId('firewall-stats-skeleton')).not.toBeInTheDocument(),
    );
    expect(screen.getByTestId('firewall-stat-allowed')).toHaveTextContent(/^12$/);
  });

  it('接口全部失败时页面不崩，四区块各自给出可见错误提示', async () => {
    mocked.getConfig.mockRejectedValue(new Error('config-down'));
    mocked.getFirewallConfig.mockRejectedValue(new Error('fw-config-down'));
    mocked.getFirewallV3Config.mockRejectedValue(new Error('v3-down'));
    mocked.getFirewallStats.mockRejectedValue(new Error('stats-down'));
    mocked.listFirewallBlocks.mockRejectedValue(new Error('blocklist-down'));
    mocked.getFirewallRejected.mockRejectedValue(new Error('rejected-down'));

    render(<FirewallPage />);

    expect(await screen.findByTestId('firewall-stats-error')).toHaveTextContent('stats-down');
    expect(await screen.findByTestId('firewall-policy-error')).toHaveTextContent('策略加载失败');
    expect(await screen.findByTestId('firewall-blocklist-error')).toHaveTextContent(
      'blocklist-down',
    );
    expect(await screen.findByTestId('firewall-rejected-error')).toHaveTextContent(
      'rejected-down',
    );
    // 骨架不残留、页面主结构仍在（降级而非白屏）
    expect(screen.getByRole('heading', { name: '命中统计' })).toBeInTheDocument();
    expect(screen.queryByTestId('firewall-stats-skeleton')).not.toBeInTheDocument();
  });
});

// ── i18n 完整性（G4） ──

function flatten(
  value: unknown,
  prefix = '',
  out: Record<string, string> = {},
): Record<string, string> {
  if (value && typeof value === 'object' && !Array.isArray(value)) {
    for (const [key, child] of Object.entries(value as Record<string, unknown>)) {
      flatten(child, prefix ? `${prefix}.${key}` : key, out);
    }
  } else {
    out[prefix] = String(value);
  }
  return out;
}

/** 取本任务负责的键：firewall.* / management.firewall.* / management.nav.firewall */
function firewallKeys(flat: Record<string, string>): string[] {
  return Object.keys(flat).filter(
    (key) =>
      key.startsWith('firewall.') ||
      key.startsWith('management.firewall.') ||
      key === 'management.nav.firewall',
  );
}

describe('FirewallPage i18n 完整性', () => {
  const zhFlat = flatten(zhCN);
  const enFlat = flatten(enUS);
  const zhKeys = firewallKeys(zhFlat).sort();
  const enKeys = firewallKeys(enFlat).sort();

  it('中英两侧键集合完全一致且数量符合预期', () => {
    expect(zhKeys.length).toBeGreaterThan(90);
    expect(zhKeys).toEqual(enKeys);
  });

  it('所有键在中英两侧均有真实文案（不是原始 key）', () => {
    for (const key of zhKeys) {
      expect(zhFlat[key]).not.toBe(key);
      expect(enFlat[key]).not.toBe(key);
      expect(zhFlat[key].trim()).not.toBe('');
      expect(enFlat[key].trim()).not.toBe('');
    }
  });

  it('i18next 能解析全部新增键（中英各一次）', async () => {
    for (const key of zhKeys) {
      expect(i18n.t(key, { lng: 'zh-CN' })).not.toBe(key);
      expect(i18n.t(key, { lng: 'en-US' })).not.toBe(key);
    }
    await i18n.changeLanguage('zh-CN');
  });
});
