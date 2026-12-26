/**
 * DanmakuList 组件单测（Task 5.6 / checklist F2、F3、F6、F8）：
 * - 撤回淡出：exitingIds 命中条目保留原位，不移位、不重排
 * - 撤回导致条目减少时滚动位置不跳变
 * - 蜜獾反击气泡渲染（带目标用户名，与普通弹幕区分）
 * - 风险分达阈值加警示标记
 * - 空态文案
 */
import { describe, it, expect, beforeAll, afterEach } from 'vitest';
import { render, screen, cleanup } from '@testing-library/react';
import DanmakuList from './DanmakuList';
import i18n from '../../i18n';
import type { DanmakuItem } from './danmakuFeed';

function makeItem(n: number, extra: Partial<DanmakuItem> = {}): DanmakuItem {
  return { id: `id-${n}`, username: `user-${n}`, content: `content-${n}`, ts: 1000 + n, ...extra };
}

function renderList(items: DanmakuItem[], overrides: Record<string, unknown> = {}) {
  return render(
    <DanmakuList
      items={items}
      pendingCount={0}
      paused={false}
      backgroundOpacity={1}
      {...overrides}
    />,
  );
}

describe('DanmakuList 撤回与风险呈现', () => {
  beforeAll(async () => {
    await i18n.changeLanguage('zh-CN');
  });

  afterEach(() => {
    cleanup();
  });

  it('暂无弹幕时展示空态文案', () => {
    renderList([]);
    expect(screen.getByText(i18n.t('danmaku.empty'))).toBeInTheDocument();
  });

  it('撤回中的条目保留原位并进入淡出态，其余条目顺序不变', () => {
    const items = [makeItem(0), makeItem(1), makeItem(2)];
    const { rerender } = renderList(items);

    rerender(
      <DanmakuList
        items={items}
        pendingCount={0}
        paused={false}
        backgroundOpacity={1}
        exitingIds={['id-1']}
      />,
    );

    // 三条仍在 DOM 中（不移位、不移除），文本顺序保持
    const text = screen.getByTestId('danmaku-scroll').textContent ?? '';
    expect(text.indexOf('content-0')).toBeGreaterThanOrEqual(0);
    expect(text.indexOf('content-0')).toBeLessThan(text.indexOf('content-1'));
    expect(text.indexOf('content-1')).toBeLessThan(text.indexOf('content-2'));

    // 被撤回条目的行带透明度过渡类
    const exitingRow = screen.getByText('content-1').closest('div');
    expect(exitingRow?.className).toContain('opacity-0');
    expect(exitingRow?.className).toContain('transition-opacity');

    // 未撤回条目不带淡出类
    const normalRow = screen.getByText('content-0').closest('div');
    expect(normalRow?.className).not.toContain('opacity-0');
  });

  it('条目减少（撤回落地）时滚动位置不跳变', () => {
    const items = [makeItem(0), makeItem(1), makeItem(2)];
    const { rerender } = renderList(items);

    const scroller = screen.getByTestId('danmaku-scroll');
    scroller.scrollTop = 120;

    rerender(
      <DanmakuList items={[makeItem(0), makeItem(2)]} pendingCount={0} paused={false} backgroundOpacity={1} />,
    );

    expect(scroller.scrollTop).toBe(120);
    expect(screen.queryByText('content-1')).not.toBeInTheDocument();
  });

  it('风险分达阈值的条目带警示标记，低风险条目不带', () => {
    const { container } = renderList([
      makeItem(0, { risk: 80 }),
      makeItem(1, { risk: 10 }),
      makeItem(2),
    ]);
    expect(container.querySelectorAll('[data-risk="high"]')).toHaveLength(1);
    expect(screen.getByText('content-0').closest('[data-risk]')).not.toBeNull();
    expect(screen.getByText('content-1').closest('[data-risk]')).toBeNull();
  });

  it('蜜獾反击气泡独立渲染并带目标用户名', () => {
    renderList([makeItem(0)], {
      bites: [{ id: 'bite-1', text: '别骂了，坐下', targetUser: '路人甲', ts: 2000 }],
    });
    expect(screen.getByTestId('danmaku-bites')).toBeInTheDocument();
    expect(screen.getByText('别骂了，坐下')).toBeInTheDocument();
    expect(screen.getByText(i18n.t('danmaku.bite.title'))).toBeInTheDocument();
    expect(
      screen.getByText(i18n.t('danmaku.bite.target', { user: '路人甲' })),
    ).toBeInTheDocument();
  });

  it('无反击气泡时不渲染气泡层', () => {
    renderList([makeItem(0)]);
    expect(screen.queryByTestId('danmaku-bites')).not.toBeInTheDocument();
  });

  it('礼物/进入提示行使用独立行样式（data-kind）', () => {
    const { container } = renderList([
      makeItem(0, { kind: 'gift', username: '', content: '小明 送出 火箭 ×2' }),
      makeItem(1, { kind: 'enter', username: '', content: '小红 进入直播间' }),
    ]);
    expect(container.querySelectorAll('[data-kind="gift"]')).toHaveLength(1);
    expect(container.querySelectorAll('[data-kind="enter"]')).toHaveLength(1);
    expect(screen.getByText('小明 送出 火箭 ×2')).toBeInTheDocument();
  });
});
