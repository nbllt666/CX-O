import { cleanup, render, screen } from '@testing-library/react';
import { afterEach, describe, expect, it } from 'vitest';
import { EmptyState } from './empty-state';
import { Skeleton, SkeletonList } from './skeleton';

/**
 * ui-v2 空态与骨架基元单测（Task 8 · H5）：
 * 骨架必须带 role="status" + aria-busy + 本地化 label（可被无障碍与测试识别），
 * 空态必须同时给出标题与可选引导文案，且不出现空白节点。
 */
afterEach(cleanup);

describe('Skeleton / SkeletonList', () => {
  it('Skeleton 为纯装饰占位：aria-hidden + 脉冲动画类', () => {
    const { container } = render(<Skeleton className="h-4 w-10" />);
    const node = container.firstElementChild as HTMLElement;
    expect(node).toHaveAttribute('aria-hidden', 'true');
    expect(node.className).toContain('animate-pulse');
    expect(node.className).toContain('h-4');
  });

  it('SkeletonList 渲染指定行数并暴露无障碍加载态', () => {
    const { container } = render(<SkeletonList rows={2} label="加载中..." />);
    const status = screen.getByRole('status');
    expect(status).toHaveAttribute('aria-busy', 'true');
    expect(status).toHaveAttribute('aria-label', '加载中...');
    expect(container.querySelectorAll('.animate-pulse')).toHaveLength(2);
  });
});

describe('EmptyState', () => {
  it('渲染标题与引导说明，供列表/无数据场景使用', () => {
    render(<EmptyState title="暂无弹幕" description="连接后自动统计" />);
    expect(screen.getByRole('status')).toBeInTheDocument();
    expect(screen.getByText('暂无弹幕')).toBeInTheDocument();
    expect(screen.getByText('连接后自动统计')).toBeInTheDocument();
  });

  it('支持图标与引导操作节点', () => {
    render(
      <EmptyState
        title="暂无数据"
        icon={<span data-testid="empty-icon" />}
        action={<button type="button">刷新</button>}
      />,
    );
    expect(screen.getByTestId('empty-icon')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: '刷新' })).toBeInTheDocument();
  });
});
