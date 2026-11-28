/**
 * ui-v2 ConfirmDialog 受控确认对话框（Liquid Glass 风格，适配 APP-Frontend 视觉体系）。
 *
 * 定位：危险/高影响操作的统一二次确认闸门（重启服务、停止服务、断开直播客户端、删除适配器等），
 * 替代分裂的 window.confirm，避免误触一次即中断服务。
 *
 * 能力：受控 open；tone='danger' 危险色；loading 期间锁按钮并拦截 Esc / 遮罩关闭；
 * Esc 关闭、点击遮罩关闭；role="dialog" + aria-modal 无障碍语义。
 */
import React from 'react';
import { cn } from '@/lib/utils';
import { Button } from './button';

export interface ConfirmDialogProps {
  /** 是否展示（受控） */
  open: boolean;
  /** 标题（建议一句话说清动作，如「重启后端服务？」） */
  title: string;
  /** 说明（须包含「操作对象 + 后果」） */
  description?: string;
  /** 确认按钮文案 */
  confirmLabel: string;
  /** 取消按钮文案 */
  cancelLabel: string;
  /** 色调：danger 用于不可逆/高影响操作 */
  tone?: 'default' | 'danger';
  /** 确认中：禁用按钮并拦截 Esc / 遮罩关闭 */
  loading?: boolean;
  /** 点击确认 */
  onConfirm: () => void;
  /** 点击取消 / Esc / 点击遮罩 */
  onCancel: () => void;
}

export function ConfirmDialog({
  open,
  title,
  description,
  confirmLabel,
  cancelLabel,
  tone = 'default',
  loading = false,
  onConfirm,
  onCancel,
}: ConfirmDialogProps) {
  const cancelRef = React.useRef<HTMLButtonElement>(null);
  const titleId = React.useId();
  const descId = React.useId();

  // 默认聚焦「取消」：误触回车时不会执行危险操作
  React.useEffect(() => {
    if (!open) return;
    cancelRef.current?.focus();
  }, [open]);

  React.useEffect(() => {
    if (!open) return;
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key !== 'Escape' || loading) return;
      e.stopPropagation();
      onCancel();
    };
    window.addEventListener('keydown', onKeyDown);
    return () => window.removeEventListener('keydown', onKeyDown);
  }, [open, loading, onCancel]);

  if (!open) return null;

  return (
    <div
      className="fixed inset-0 z-[100] flex items-center justify-center bg-black/55 p-4 backdrop-blur-sm"
      onClick={(e) => {
        // 仅点击遮罩本身关闭；点击对话框内部不关闭
        if (e.target !== e.currentTarget || loading) return;
        onCancel();
      }}
    >
      <div
        role="dialog"
        aria-modal="true"
        aria-labelledby={titleId}
        aria-describedby={description ? descId : undefined}
        className={cn(
          'w-full max-w-sm rounded-[var(--radius-lg)] border p-5 shadow-2xl backdrop-blur-xl',
          tone === 'danger'
            ? 'border-red-500/35 bg-[rgba(38,20,24,0.94)]'
            : 'border-[var(--glass-border)] bg-[rgba(24,24,30,0.94)]',
        )}
      >
        <h2 id={titleId} className="text-sm font-semibold text-[var(--text-primary)]">
          {title}
        </h2>
        {description && (
          <p
            id={descId}
            className="mt-2 text-xs leading-relaxed text-[var(--text-secondary)]"
          >
            {description}
          </p>
        )}
        <div className="mt-4 flex justify-end gap-2">
          <Button
            ref={cancelRef}
            type="button"
            variant="secondary"
            size="sm"
            onClick={onCancel}
            disabled={loading}
          >
            {cancelLabel}
          </Button>
          <Button
            type="button"
            variant={tone === 'danger' ? 'danger' : 'primary'}
            size="sm"
            loading={loading}
            onClick={onConfirm}
          >
            {confirmLabel}
          </Button>
        </div>
      </div>
    </div>
  );
}
