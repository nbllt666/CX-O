import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { ConfirmDialog } from './confirm-dialog';

/**
 * ConfirmDialog 单测：受控开关、确认/取消回调、Esc 与遮罩关闭、loading 锁定、危险色。
 */
const baseProps = {
  title: '重启后端服务？',
  description: '操作对象：本机后端服务。后果：正在进行的任务会中断。',
  confirmLabel: '确认重启',
  cancelLabel: '取消',
};

afterEach(cleanup);

describe('ConfirmDialog', () => {
  it('open=false 时不渲染对话框', () => {
    render(<ConfirmDialog {...baseProps} open={false} onConfirm={vi.fn()} onCancel={vi.fn()} />);
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
  });

  it('open=true 时渲染无障碍对话框：role/aria-modal/标题与说明关联', () => {
    render(<ConfirmDialog {...baseProps} open onConfirm={vi.fn()} onCancel={vi.fn()} />);
    const dialog = screen.getByRole('dialog');
    expect(dialog).toHaveAttribute('aria-modal', 'true');
    // aria-labelledby / aria-describedby 指向真实文本节点
    const labelId = dialog.getAttribute('aria-labelledby');
    const descId = dialog.getAttribute('aria-describedby');
    expect(document.getElementById(labelId as string)).toHaveTextContent('重启后端服务？');
    expect(document.getElementById(descId as string)).toHaveTextContent('操作对象');
  });

  it('点击确认触发 onConfirm，点击取消只触发 onCancel', () => {
    const onConfirm = vi.fn();
    const onCancel = vi.fn();
    render(<ConfirmDialog {...baseProps} open onConfirm={onConfirm} onCancel={onCancel} />);

    fireEvent.click(screen.getByRole('button', { name: '确认重启' }));
    expect(onConfirm).toHaveBeenCalledTimes(1);
    expect(onCancel).not.toHaveBeenCalled();

    fireEvent.click(screen.getByRole('button', { name: '取消' }));
    expect(onCancel).toHaveBeenCalledTimes(1);
    expect(onConfirm).toHaveBeenCalledTimes(1);
  });

  it('Esc 关闭，loading 期间 Esc 不关闭', () => {
    const onCancel = vi.fn();
    const { rerender } = render(
      <ConfirmDialog {...baseProps} open onConfirm={vi.fn()} onCancel={onCancel} />,
    );
    fireEvent.keyDown(window, { key: 'Escape' });
    expect(onCancel).toHaveBeenCalledTimes(1);

    rerender(<ConfirmDialog {...baseProps} open loading onConfirm={vi.fn()} onCancel={onCancel} />);
    fireEvent.keyDown(window, { key: 'Escape' });
    expect(onCancel).toHaveBeenCalledTimes(1);
  });

  it('点击遮罩关闭，点击对话框内部不关闭', () => {
    const onCancel = vi.fn();
    render(<ConfirmDialog {...baseProps} open onConfirm={vi.fn()} onCancel={onCancel} />);

    fireEvent.click(screen.getByRole('dialog'));
    expect(onCancel).not.toHaveBeenCalled();

    const overlay = screen.getByRole('dialog').parentElement as HTMLElement;
    fireEvent.click(overlay);
    expect(onCancel).toHaveBeenCalledTimes(1);
  });

  it('loading 期间两个按钮均禁用', () => {
    render(<ConfirmDialog {...baseProps} open loading onConfirm={vi.fn()} onCancel={vi.fn()} />);
    expect(screen.getByRole('button', { name: '确认重启' })).toBeDisabled();
    expect(screen.getByRole('button', { name: '取消' })).toBeDisabled();
  });

  it('tone=danger 时确认按钮使用危险色 token', () => {
    render(
      <ConfirmDialog {...baseProps} open tone="danger" onConfirm={vi.fn()} onCancel={vi.fn()} />,
    );
    // 危险色收敛到主题 token（--color-error），不再硬编码 Tailwind 调色板色
    expect(screen.getByRole('button', { name: '确认重启' })).toHaveClass(
      'bg-[var(--color-error)]',
    );
  });
});
