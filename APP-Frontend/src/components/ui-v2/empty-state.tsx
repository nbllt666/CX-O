/**
 * ui-v2 EmptyState 空态基元（APP-Frontend 视觉体系）。
 *
 * 定位：列表/详情区块的统一空态（无数据、无弹幕、无回复），
 * 必须同时给出「发生了什么」的标题与「下一步做什么」的可选引导，
 * 避免出现空白区域或永久转圈。
 *
 * 无障碍：role="status"，标题与说明均为真实文本节点；
 * 文案由调用方经 i18n 传入（组件本身不做 i18n）。
 */
import React from 'react';
import { cn } from '@/lib/utils';

export interface EmptyStateProps {
  /** 空态标题（必填，说明「当前没有内容」） */
  title: string;
  /** 补充说明 / 引导操作（可选） */
  description?: string;
  /** 前置图标（lucide 图标节点） */
  icon?: React.ReactNode;
  /** 引导操作区（可选，如「去连接」「刷新」按钮） */
  action?: React.ReactNode;
  /** 附加类（如紧凑布局时覆盖 padding） */
  className?: string;
}

export function EmptyState({
  title,
  description,
  icon,
  action,
  className,
}: EmptyStateProps) {
  return (
    <div
      role="status"
      className={cn(
        'flex flex-col items-center justify-center gap-2 rounded-xl border border-dashed border-[var(--glass-border)] px-4 py-8 text-center',
        className,
      )}
    >
      {icon && <div className="text-[var(--text-secondary)] opacity-70">{icon}</div>}
      <p className="text-sm text-[var(--text-secondary)]">{title}</p>
      {description && (
        <p className="text-xs leading-relaxed text-[var(--text-secondary)] opacity-70">
          {description}
        </p>
      )}
      {action}
    </div>
  );
}
