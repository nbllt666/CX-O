/**
 * 弹幕滚动列表：时间戳 + 昵称 + 内容，新弹幕自动滚到底。
 *
 * 视觉结构：背景玻璃层（不透明度独立可调）与文字层分离，
 * 避免调节窗口透明度时文字一并变淡。
 *
 * 滚动口径：paused=false 时 items **增加**即滚到底；paused=true 时
 * 新弹幕在 reducer 层进缓存（见 danmakuFeed.ts），列表本身不更新，
 * 恢复后由 flush 一次性补齐并触发滚动。
 * 撤回（remove）导致条目减少时**不滚动**，保持读者当前滚动位置不跳变。
 *
 * 撤回动效：exitingIds 中的条目保留在原位置做 opacity 过渡（不移位、不重排），
 * reducer 在过渡结束后真正移除该条，此时列表才发生自然收拢。
 *
 * 蜜獾反击气泡：bites 为独立展示层（顶部悬浮），与普通弹幕样式和滚动节奏分离。
 */
import { useEffect, useRef } from 'react';
import { useTranslation } from 'react-i18next';
import clsx from 'clsx';
import { Gift, LogIn, ShieldAlert } from 'lucide-react';
import type { DanmakuItem } from './danmakuFeed';

/** 风险分展示阈值：达阈值加轻微警示色（服务端 risk 0-100） */
export const RISK_WARN_THRESHOLD = 60;

/** 蜜獾反击气泡（由页面根据 danmaku_bite 帧维护，含过期回收） */
export interface DanmakuBiteItem {
  id: string;
  text: string;
  targetUser?: string;
  ts: number;
}

interface DanmakuListProps {
  items: DanmakuItem[];
  /** 暂停期缓存条数（用于角标提示） */
  pendingCount: number;
  paused: boolean;
  /** 背景玻璃层不透明度 0.1~1 */
  backgroundOpacity: number;
  /** 正在淡出中的弹幕 id（撤回过渡期），命中的条目保持原位只做透明度过渡 */
  exitingIds?: string[];
  /** 蜜獾反击气泡（最近若干条，页面负责过期回收） */
  bites?: DanmakuBiteItem[];
}

function formatTime(ts: number): string {
  return new Date(ts).toLocaleTimeString('zh-CN', { hour12: false });
}

export default function DanmakuList({
  items,
  pendingCount,
  paused,
  backgroundOpacity,
  exitingIds,
  bites,
}: DanmakuListProps) {
  const { t } = useTranslation();
  const scrollRef = useRef<HTMLDivElement>(null);
  /** 上一帧渲染条数：仅「增加」时滚到底，撤回导致的减少不移动滚动位置 */
  const prevCountRef = useRef(items.length);

  useEffect(() => {
    const prevCount = prevCountRef.current;
    prevCountRef.current = items.length;
    if (paused) return;
    if (items.length <= prevCount) return;
    const el = scrollRef.current;
    if (el) {
      el.scrollTop = el.scrollHeight;
    }
  }, [items.length, paused]);

  const exitingSet = new Set(exitingIds ?? []);
  const biteList = bites ?? [];

  return (
    <div className="relative min-h-0 flex-1">
      {/* 背景玻璃层：opacity 仅作用于本层，文字保持全亮 */}
      <div
        aria-hidden
        className="absolute inset-0 rounded-xl"
        style={{
          background: 'var(--glass-bg-strong)',
          border: '1px solid var(--glass-border)',
          boxShadow: 'var(--glass-shadow)',
          backdropFilter: 'blur(var(--glass-blur)) saturate(1.4)',
          WebkitBackdropFilter: 'blur(var(--glass-blur)) saturate(1.4)',
          opacity: backgroundOpacity,
        }}
      />

      {/* 弹幕文字层 */}
      <div
        ref={scrollRef}
        data-testid="danmaku-scroll"
        className="absolute inset-0 overflow-y-auto px-3 py-2"
      >
        {items.length === 0 ? (
          <div className="flex h-full items-center justify-center text-xs text-muted-foreground">
            {t('danmaku.empty')}
          </div>
        ) : (
          items.map((item) => {
            const exiting = exitingSet.has(item.id);
            const exitClass = exiting ? 'opacity-0 transition-opacity duration-300 ease-out' : '';

            // 礼物/进入提示行：居中的弱化提示，不参与「时间戳 + 昵称 + 内容」弹幕版式
            if (item.kind) {
              return (
                <div
                  key={item.id}
                  data-kind={item.kind}
                  className={clsx(
                    'flex items-center justify-center gap-1.5 py-0.5 text-xs text-muted-foreground',
                    exitClass,
                  )}
                >
                  {item.kind === 'gift' ? (
                    <Gift className="h-3 w-3 shrink-0" style={{ color: 'var(--color-primary)' }} />
                  ) : (
                    <LogIn className="h-3 w-3 shrink-0" style={{ color: 'var(--color-accent)' }} />
                  )}
                  <span className="min-w-0 break-all">{item.content}</span>
                </div>
              );
            }

            const risky = item.risk !== undefined && item.risk >= RISK_WARN_THRESHOLD;

            return (
              <div
                key={item.id}
                data-risk={risky ? 'high' : undefined}
                className={clsx(
                  'flex items-baseline gap-2 py-0.5 text-sm leading-5',
                  exitClass,
                )}
              >
                {/* 风险标记：达阈值时用警示色竖条，颜色取自主题 token */}
                {risky && (
                  <span
                    aria-hidden
                    className="h-3 w-0.5 shrink-0 self-center rounded-full"
                    style={{ background: 'var(--color-warning)' }}
                  />
                )}
                <span className="shrink-0 text-[10px] text-muted-foreground">
                  {formatTime(item.ts)}
                </span>
                <span
                  className="shrink-0 font-medium"
                  style={{ color: item.color || 'var(--color-accent)' }}
                >
                  {item.username || t('danmaku.anonymous')}
                </span>
                <span className="min-w-0 break-all text-foreground">{item.content}</span>
              </div>
            );
          })
        )}
      </div>

      {/* 蜜獾反击气泡：独立悬浮层，与普通弹幕行样式明显区分 */}
      {biteList.length > 0 && (
        <div
          data-testid="danmaku-bites"
          className="pointer-events-none absolute left-2 right-2 top-2 z-10 flex flex-col gap-1"
        >
          {biteList.map((bite) => (
            <div
              key={bite.id}
              className="flex items-center gap-1.5 rounded-lg px-2 py-1 text-xs"
              style={{
                background: 'var(--glass-bg-strong)',
                border: '1px solid var(--color-primary)',
                backdropFilter: 'blur(var(--glass-blur))',
                WebkitBackdropFilter: 'blur(var(--glass-blur))',
              }}
            >
              <ShieldAlert className="h-3.5 w-3.5 shrink-0" style={{ color: 'var(--color-primary)' }} />
              <span className="shrink-0 font-bold" style={{ color: 'var(--color-primary)' }}>
                {t('danmaku.bite.title')}
              </span>
              {bite.targetUser && (
                <span className="shrink-0 text-muted-foreground">
                  {t('danmaku.bite.target', { user: bite.targetUser })}
                </span>
              )}
              <span className="min-w-0 break-all text-foreground">{bite.text}</span>
            </div>
          ))}
        </div>
      )}

      {/* 暂停角标：提示缓存中的弹幕条数 */}
      {paused && (
        <div className="glass-panel absolute bottom-2 right-2 px-2 py-0.5 text-[10px] text-muted-foreground">
          {t('danmaku.pausedBuffer', { count: pendingCount })}
        </div>
      )}
    </div>
  );
}
