/**
 * ui-v2 Skeleton 加载骨架基元（APP-Frontend 视觉体系）。
 *
 * 定位：列表/详情页「首次加载」的占位骨架，替代裸文字「加载中」，
 * 避免出现「空白区域一直转圈」或「无形状跳动」。仅消费既有 token，不引入新色值。
 *
 * 无障碍：容器 role="status" + aria-busy="true" + aria-label，
 * 由调用方传入本地化文案（组件本身不做 i18n，避免与 i18next 实例耦合）。
 */
import React from 'react';
import { cn } from '@/lib/utils';

export interface SkeletonProps extends React.HTMLAttributes<HTMLDivElement> {
  /** 形状尺寸由 className 决定（如 h-14 w-full） */
  className?: string;
}

/** 单个骨架块：脉冲占位 */
export function Skeleton({ className, ...props }: SkeletonProps) {
  return (
    <div
      aria-hidden="true"
      className={cn('animate-pulse rounded-lg bg-[rgba(255,255,255,0.08)]', className)}
      {...props}
    />
  );
}

export interface SkeletonListProps {
  /** 占位行数（默认 3） */
  rows?: number;
  /** 单行高度类（默认 h-14） */
  rowClassName?: string;
  /** 无障碍朗读文案（由调用方传入本地化「加载中」） */
  label?: string;
  /** 外层容器附加类 */
  className?: string;
}

/** 列表骨架：玻璃面板内若干等高占位行 */
export function SkeletonList({
  rows = 3,
  rowClassName = 'h-14',
  label,
  className,
}: SkeletonListProps) {
  return (
    <div
      role="status"
      aria-busy="true"
      aria-label={label}
      className={cn('glass-panel space-y-2 p-4', className)}
    >
      {Array.from({ length: rows }).map((_, index) => (
        <Skeleton key={index} className={cn('w-full', rowClassName)} />
      ))}
    </div>
  );
}
