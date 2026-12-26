/**
 * DanmakuPage 帧处置单测（Task 5.6 / checklist F1、F1b、F2、F4、F5、F6、F8）：
 * - 旧帧（无 msg_id）仍渲染；msg_id 优先作为条目 id
 * - danmaku_removed：先淡出后移除，未知 msg_id 安全忽略
 * - danmaku_bite：反击气泡渲染
 * - gift / enter：列表内提示行
 * - firewall_stats：拦截计数角标 + 审核降级态
 * - stream / response：打字机字幕（终稿覆盖增量）
 */
import { describe, it, expect, beforeAll, beforeEach, afterEach, vi } from 'vitest';
import { render, screen, cleanup, act, waitFor } from '@testing-library/react';
import DanmakuPage from './DanmakuPage';
import i18n from '../i18n';
import type {
  LiveDanmakuBiteData,
  LiveDanmakuData,
  LiveDanmakuRemovedData,
  LiveEnterData,
  LiveFirewallStatsData,
  LiveGiftData,
  StreamContentMeta,
} from '@/hooks/useLiveWebSocket';

/** 打桩 useLiveWebSocket：把页面的帧回调抓出来，由用例直接驱动 */
const liveWs = vi.hoisted(() => ({
  onDanmaku: undefined as ((d: LiveDanmakuData) => void) | undefined,
  onDanmakuRemoved: undefined as ((d: LiveDanmakuRemovedData) => void) | undefined,
  onBite: undefined as ((d: LiveDanmakuBiteData) => void) | undefined,
  onStreamContent: undefined as ((c: string, m?: StreamContentMeta) => void) | undefined,
  onGift: undefined as ((d: LiveGiftData) => void) | undefined,
  onEnter: undefined as ((d: LiveEnterData) => void) | undefined,
  onFirewallStats: undefined as ((d: LiveFirewallStatsData) => void) | undefined,
  onConnect: undefined as (() => void) | undefined,
}));

vi.mock('@/hooks/useLiveWebSocket', () => ({
  useLiveWebSocket: (options: Record<string, unknown>) => {
    liveWs.onDanmaku = options.onDanmaku as typeof liveWs.onDanmaku;
    liveWs.onDanmakuRemoved = options.onDanmakuRemoved as typeof liveWs.onDanmakuRemoved;
    liveWs.onBite = options.onBite as typeof liveWs.onBite;
    liveWs.onStreamContent = options.onStreamContent as typeof liveWs.onStreamContent;
    liveWs.onGift = options.onGift as typeof liveWs.onGift;
    liveWs.onEnter = options.onEnter as typeof liveWs.onEnter;
    liveWs.onFirewallStats = options.onFirewallStats as typeof liveWs.onFirewallStats;
    liveWs.onConnect = options.onConnect as typeof liveWs.onConnect;
    return {
      isConnected: true,
      reconnectExhausted: false,
      sendMessage: vi.fn(),
      sendAudio: vi.fn(),
      disconnect: vi.fn(),
      reconnect: vi.fn(),
      connectionCount: 1,
    };
  },
}));

/** 渲染页面并模拟连接建立（页面连接态由 onConnect 驱动） */
function renderPage() {
  const view = render(<DanmakuPage />);
  act(() => {
    liveWs.onConnect?.();
  });
  return view;
}

function resetCallbacks(): void {
  liveWs.onDanmaku = undefined;
  liveWs.onDanmakuRemoved = undefined;
  liveWs.onBite = undefined;
  liveWs.onStreamContent = undefined;
  liveWs.onGift = undefined;
  liveWs.onEnter = undefined;
  liveWs.onFirewallStats = undefined;
  liveWs.onConnect = undefined;
}

describe('DanmakuPage 弹幕/直播呈现', () => {
  beforeAll(async () => {
    await i18n.changeLanguage('zh-CN');
  });

  beforeEach(() => {
    // 让 SubtitleDisplay 打字机在一次回调内完成（jsdom 无可靠 rAF，与既有字幕源用例同口径）
    let fakeNow = performance.now();
    vi.stubGlobal('requestAnimationFrame', (cb: FrameRequestCallback) => {
      fakeNow += 100_000;
      cb(fakeNow);
      return 0;
    });
    vi.stubGlobal('cancelAnimationFrame', () => {});
  });

  afterEach(() => {
    cleanup();
    vi.clearAllMocks();
    vi.unstubAllGlobals();
    resetCallbacks();
  });

  it('空态可见，旧帧（无 msg_id）仍渲染，msg_id 优先作为 id', () => {
    const { container } = renderPage();
    expect(screen.getByText(i18n.t('danmaku.empty'))).toBeInTheDocument();

    act(() => {
      // 旧格式帧：只有 id
      liveWs.onDanmaku?.({ id: 'legacy-1', content: '旧格式弹幕' });
      // 新格式帧：msg_id 优先
      liveWs.onDanmaku?.({ id: 'legacy-2', msg_id: 'm-2', content: '新格式弹幕', risk: 70 });
    });

    expect(screen.getByText('旧格式弹幕')).toBeInTheDocument();
    expect(screen.getByText('新格式弹幕')).toBeInTheDocument();
    expect(screen.queryByText(i18n.t('danmaku.empty'))).not.toBeInTheDocument();
    // 风险分达阈值的条目带警示标记（F8）
    expect(container.querySelectorAll('[data-risk="high"]')).toHaveLength(1);
  });

  it('danmaku_removed：先淡出（仍在 DOM）再移除，未知 msg_id 安全忽略', async () => {
    renderPage();

    act(() => {
      liveWs.onDanmaku?.({ id: 'x', msg_id: 'm-1', content: '待撤回弹幕' });
      liveWs.onDanmaku?.({ id: 'y', msg_id: 'm-2', content: '保留弹幕' });
    });

    // 未知 msg_id 的撤回：不抛错、不影响任何条目
    act(() => {
      liveWs.onDanmakuRemoved?.({ msg_id: 'unknown-id', reason: 'not_found' });
    });
    expect(screen.getByText('待撤回弹幕')).toBeInTheDocument();
    expect(screen.getByText('保留弹幕')).toBeInTheDocument();

    // 已知 msg_id：立即进入淡出态（不移位，仍在 DOM 中）
    act(() => {
      liveWs.onDanmakuRemoved?.({ msg_id: 'm-1', reason: 'malicious' });
    });
    const fadingRow = screen.getByText('待撤回弹幕').closest('div');
    expect(fadingRow?.className).toContain('opacity-0');
    expect(screen.getByText('保留弹幕')).toBeInTheDocument();

    // 过渡结束后真正移除，未撤回条目保留
    await waitFor(
      () => {
        expect(screen.queryByText('待撤回弹幕')).not.toBeInTheDocument();
      },
      { timeout: 3000 },
    );
    expect(screen.getByText('保留弹幕')).toBeInTheDocument();
  });

  it('danmaku_bite：反击气泡渲染并带目标用户名', () => {
    renderPage();

    act(() => {
      liveWs.onBite?.({ text: '别骂了，请文明发言', target_user: '路人甲', ts: 1700000000000 });
    });

    expect(screen.getByTestId('danmaku-bites')).toBeInTheDocument();
    expect(screen.getByText('别骂了，请文明发言')).toBeInTheDocument();
    expect(screen.getByText(i18n.t('danmaku.bite.title'))).toBeInTheDocument();
    expect(screen.getByText(i18n.t('danmaku.bite.target', { user: '路人甲' }))).toBeInTheDocument();
  });

  it('gift / enter：列表内提示行渲染，字段缺失时容错', () => {
    const { container } = renderPage();

    act(() => {
      liveWs.onGift?.({ user: { username: '小王' }, gift_name: '火箭', num: 2 });
      liveWs.onEnter?.({ user: { username: '小红' } });
      // 字段缺失：不得抛错，走匿名/占位兜底
      liveWs.onGift?.({});
    });

    expect(screen.getByText(/小王/)).toBeInTheDocument();
    expect(screen.getByText(/火箭/)).toBeInTheDocument();
    expect(screen.getByText(/小红/)).toBeInTheDocument();
    expect(container.querySelectorAll('[data-kind="gift"]')).toHaveLength(2);
    expect(container.querySelectorAll('[data-kind="enter"]')).toHaveLength(1);
  });

  it('firewall_stats：拦截计数角标 + 审核降级态（未收到时默认不显示降级）', () => {
    renderPage();

    // 未收到统计帧：不显示角标与降级态
    expect(screen.queryByTestId('danmaku-blocked-badge')).not.toBeInTheDocument();
    expect(screen.queryByText(i18n.t('danmaku.status.degraded'))).not.toBeInTheDocument();

    act(() => {
      liveWs.onFirewallStats?.({ stats: { blocked: 7, llm_degraded: 0 } });
    });
    expect(screen.getByText(i18n.t('danmaku.blockedBadge', { count: 7 }))).toBeInTheDocument();
    expect(screen.queryByText(i18n.t('danmaku.status.degraded'))).not.toBeInTheDocument();

    act(() => {
      liveWs.onFirewallStats?.({ stats: { blocked: 9, llm_degraded: 3 } });
    });
    expect(screen.getByText(i18n.t('danmaku.blockedBadge', { count: 9 }))).toBeInTheDocument();
    expect(screen.getByText(i18n.t('danmaku.status.degraded'))).toBeInTheDocument();
  });

  it('firewall_stats：llm_degraded / degraded 任一为真即切到「审核降级」态并显示琥珀色点', () => {
    const { container } = renderPage();
    expect(screen.queryByText(i18n.t('danmaku.status.degraded'))).not.toBeInTheDocument();

    // 布尔型 llm_degraded（后端新口径）
    act(() => {
      liveWs.onFirewallStats?.({ stats: { llm_degraded: true } });
    });
    expect(screen.getByText(i18n.t('danmaku.status.degraded'))).toBeInTheDocument();
    expect(container.querySelector('[class*="color-warning"]')).not.toBeNull();

    // 恢复：显式 false 即退回连接态文案
    act(() => {
      liveWs.onFirewallStats?.({ stats: { llm_degraded: false } });
    });
    expect(screen.queryByText(i18n.t('danmaku.status.degraded'))).not.toBeInTheDocument();

    // 顶层 degraded（/api/firewall/stats 顶层口径）同样生效
    act(() => {
      liveWs.onFirewallStats?.({ degraded: true });
    });
    expect(screen.getByText(i18n.t('danmaku.status.degraded'))).toBeInTheDocument();
  });

  it('stream / response：字幕以打字机呈现，终稿覆盖增量且新一轮不拼接', () => {
    renderPage();

    act(() => {
      liveWs.onStreamContent?.('你', { final: false });
      liveWs.onStreamContent?.('好', { final: false });
    });
    expect(screen.getByText('你好')).toBeInTheDocument();

    // 终稿为整段全文：覆盖累计缓冲，不出现「你好你好」
    act(() => {
      liveWs.onStreamContent?.('你好呀', { final: true });
    });
    expect(screen.getByText('你好呀')).toBeInTheDocument();
    expect(screen.queryByText('你好你好呀')).not.toBeInTheDocument();

    // 新一轮首个分片：重置后累加，不拼接上一轮终稿
    act(() => {
      liveWs.onStreamContent?.('下一轮', { final: false });
    });
    expect(screen.getByText('下一轮')).toBeInTheDocument();
    expect(screen.queryByText('你好呀下一轮')).not.toBeInTheDocument();
  });
});
