/**
 * 弹幕窗页面（路由 /danmaku）：直播弹幕实时流。
 *
 * 组成：
 * - DanmakuToolbar：连接状态 + 暂停/清屏/置顶/背景不透明度/鼠标穿透/隐藏
 * - DanmakuList：弹幕滚动列表（danmakuFeed 状态机支撑暂停缓存、恢复补齐）
 * - SubtitleDisplay：AI 回复打字机字幕（stream 增量累加 / response 终稿覆盖）
 *
 * 数据源：useLiveWebSocket 订阅直播帧，传输层自带指数退避重连，
 * 后端不可达时状态灯显示「未连接/重连中」，列表保留已有内容，不崩溃。
 *
 * 帧处置口径：
 * - danmaku：入渲染队列（id 优先 msg_id，旧帧无 msg_id 用本地兜底 id）
 * - danmaku_removed：先标记 exitingIds 做淡出（不移位），过渡结束再 dispatch remove；
 *   未知 msg_id 由 reducer 幂等忽略，不报错、不改动列表
 * - danmaku_bite：蜜獾反击气泡（保留最近 3 条，10s 过期）
 * - gift / enter：列表内提示行（样式与普通弹幕区分，不打断滚动节奏）
 * - firewall_stats：右上角拦截计数角标 + 审核降级态（未收到时不显示降级）
 *
 * 状态记忆（danmakuStore persist）：
 * - 置顶/背景不透明度/暂停滚动：本页挂载时直接应用持久化值；
 * - 显隐：窗口被创建即上报 visible=true，用户点「隐藏」置 false。
 *   重启后由主进程读取持久化 visible 决定是否创建弹幕窗——恢复逻辑已在
 *   electron/main.ts 启动流程实现（读取 cxo-pet-danmaku 存储，visible=true 时恢复）。
 *
 * 鼠标穿透：
 * - 会话内状态，刻意不持久化（重启默认关闭，防误锁窗口）；
 * - 恢复入口为主进程托盘菜单/全局快捷键（electron/main.ts 均已实现），
 *   穿透开启时工具条下方给出一行恢复提示。
 *
 * 全局快捷键（CommandOrControl+Shift+D 唤起/隐藏弹幕窗）：
 * - 已由主进程 globalShortcut 注册（electron/main.ts），渲染层无需处理。
 */
import { useCallback, useEffect, useReducer, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { ShieldAlert } from 'lucide-react';
import DanmakuList from '@/components/danmaku/DanmakuList';
import type { DanmakuBiteItem } from '@/components/danmaku/DanmakuList';
import DanmakuToolbar from '@/components/danmaku/DanmakuToolbar';
import type { DanmakuConnectionStatus } from '@/components/danmaku/DanmakuToolbar';
import {
  danmakuFeedReducer,
  initialDanmakuFeedState,
  toDanmakuItem,
} from '@/components/danmaku/danmakuFeed';
import type { DanmakuItem, DanmakuItemKind } from '@/components/danmaku/danmakuFeed';
import SubtitleDisplay from '@/components/live/SubtitleDisplay';
import { useLiveWebSocket } from '@/hooks/useLiveWebSocket';
import type {
  LiveDanmakuBiteData,
  LiveDanmakuRemovedData,
  LiveEnterData,
  LiveFirewallStatsData,
  LiveGiftData,
  StreamContentMeta,
} from '@/hooks/useLiveWebSocket';
import { useDanmakuStore } from '@/store/danmakuStore';

/** 撤回淡出过渡时长（ms）：与 DanmakuList 的 transition-opacity duration-300 对齐 */
const REMOVE_FADE_MS = 320;
/** 蜜獾反击气泡保留条数上限 */
const MAX_BITES = 3;
/** 蜜獾反击气泡存活时长（ms） */
const BITE_TTL_MS = 10000;

export default function DanmakuPage() {
  const { t } = useTranslation();
  const paused = useDanmakuStore((s) => s.paused);
  const setPaused = useDanmakuStore((s) => s.setPaused);
  const alwaysOnTop = useDanmakuStore((s) => s.alwaysOnTop);
  const setAlwaysOnTop = useDanmakuStore((s) => s.setAlwaysOnTop);
  const backgroundOpacity = useDanmakuStore((s) => s.backgroundOpacity);
  const setBackgroundOpacity = useDanmakuStore((s) => s.setBackgroundOpacity);
  const setVisible = useDanmakuStore((s) => s.setVisible);

  const [feed, dispatch] = useReducer(danmakuFeedReducer, initialDanmakuFeedState);
  const [status, setStatus] = useState<DanmakuConnectionStatus>('connecting');
  // 鼠标穿透：会话内状态，不持久化（见文件头注释）
  const [clickThrough, setClickThrough] = useState(false);
  // 撤回过渡期的弹幕 id（保留原位做透明度过渡，过渡结束后真正移除）
  const [exitingIds, setExitingIds] = useState<string[]>([]);
  // 蜜獾反击气泡（最近 MAX_BITES 条，BITE_TTL_MS 后回收）
  const [bites, setBites] = useState<DanmakuBiteItem[]>([]);
  // AI 回复字幕（stream 增量累加 / response 终稿覆盖）
  const [subtitle, setSubtitle] = useState('');
  // 审核统计：拦截计数角标 + 降级态（未收到 firewall_stats 时默认不显示降级）
  const [blockedCount, setBlockedCount] = useState(0);
  const [degraded, setDegraded] = useState(false);
  // 区分「未连接」与「重连中」：曾连接成功后断开才算重连
  const hasConnectedRef = useRef(false);
  // 弹幕/提示行/气泡 id 兜底序号（同毫秒防碰撞）
  const seqRef = useRef(0);
  // 字幕增量累加缓冲（response 终稿按整段覆盖）
  const streamBufferRef = useRef('');
  // 上一轮是否已收口（终稿到达或初始态）：新一轮首个分片先重置，不拼接上一轮文本
  const streamFinalizedRef = useRef(true);
  // 定时器集合：卸载时统一清理，避免 setState on unmounted
  const timersRef = useRef<Set<number>>(new Set());

  const scheduleTimer = useCallback((fn: () => void, delay: number) => {
    const id = window.setTimeout(() => {
      timersRef.current.delete(id);
      fn();
    }, delay);
    timersRef.current.add(id);
  }, []);

  useEffect(() => {
    const timers = timersRef.current;
    return () => {
      timers.forEach((id) => window.clearTimeout(id));
      timers.clear();
    };
  }, []);

  // 窗口被创建/显示即视为用户希望其可见：上报记忆供重启恢复
  useEffect(() => {
    setVisible(true);
  }, [setVisible]);

  // 托盘菜单/全局快捷键切换显隐：主进程回播 danmaku:visibility-changed，
  // 此处同步到 store 的显隐记忆，避免重启后按过期 visible 恢复窗口。
  useEffect(() => {
    const unsubscribe = window.electronAPI?.onDanmakuVisibility?.((visible) => {
      setVisible(visible);
    });
    return () => {
      unsubscribe?.();
    };
  }, [setVisible]);

  // 置顶：挂载时应用持久化值，后续切换即时同步主进程
  useEffect(() => {
    void window.electronAPI?.setAlwaysOnTop(alwaysOnTop);
  }, [alwaysOnTop]);

  // 鼠标穿透：ignore=true 完全穿透（主进程语义）；恢复时主进程带 forward 保留 hover 转发
  useEffect(() => {
    void window.electronAPI?.setIgnoreMouseEvents(clickThrough);
  }, [clickThrough]);

  /** 入列一条提示行（gift/enter）：暂停期同样进缓存，保持与普通弹幕一致的节奏 */
  const pushNotice = useCallback((kind: DanmakuItemKind, content: string) => {
    if (!content) return;
    const now = Date.now();
    const item: DanmakuItem = {
      id: `notice-${now}-${seqRef.current++}`,
      username: '',
      content,
      kind,
      ts: now,
    };
    dispatch({ type: useDanmakuStore.getState().paused ? 'buffer' : 'append', item });
  }, []);

  const handleDanmaku = useCallback((data: Parameters<typeof toDanmakuItem>[0]) => {
    const item = toDanmakuItem(data, Date.now(), seqRef.current++);
    if (!item) return;
    // 暂停时新弹幕进缓存不滚动；恢复后 flush 补齐。读 getState 保证取到最新值
    dispatch({ type: useDanmakuStore.getState().paused ? 'buffer' : 'append', item });
  }, []);

  const handleRemoved = useCallback(
    (data: LiveDanmakuRemovedData) => {
      const id = data.msg_id?.trim();
      if (!id) return;
      // 先进入淡出态（不移位），过渡结束后再真正移除；未知 id 由 reducer 幂等忽略
      setExitingIds((prev) => (prev.includes(id) ? prev : [...prev, id]));
      scheduleTimer(() => {
        dispatch({ type: 'remove', id });
        setExitingIds((prev) => prev.filter((x) => x !== id));
      }, REMOVE_FADE_MS);
    },
    [scheduleTimer],
  );

  const handleBite = useCallback(
    (data: LiveDanmakuBiteData) => {
      const text = (data.text ?? '').trim();
      if (!text) return;
      const ts = typeof data.ts === 'number' ? data.ts : Date.now();
      const bite: DanmakuBiteItem = {
        id: `bite-${ts}-${seqRef.current++}`,
        text,
        targetUser: (data.target_user ?? '').trim() || undefined,
        ts,
      };
      setBites((prev) => [...prev, bite].slice(-MAX_BITES));
      scheduleTimer(() => {
        setBites((prev) => prev.filter((b) => b.id !== bite.id));
      }, BITE_TTL_MS);
    },
    [scheduleTimer],
  );

  const handleGift = useCallback(
    (data: LiveGiftData) => {
      const username = (data.user?.username ?? '').trim() || t('danmaku.anonymous');
      const giftName = (data.gift_name ?? '').trim() || t('danmaku.giftUnknown');
      const num = typeof data.num === 'number' && data.num > 0 ? data.num : 1;
      pushNotice('gift', t('danmaku.gift', { user: username, gift: giftName, num }));
    },
    [pushNotice, t],
  );

  const handleEnter = useCallback(
    (data: LiveEnterData) => {
      const username = (data.user?.username ?? '').trim() || t('danmaku.anonymous');
      pushNotice('enter', t('danmaku.enter', { user: username }));
    },
    [pushNotice, t],
  );

  const handleStream = useCallback((content: string, meta?: StreamContentMeta) => {
    if (!content) return;
    if (meta?.final) {
      // 终稿整段覆盖累计缓冲，避免与增量分片重复
      streamBufferRef.current = content;
      streamFinalizedRef.current = true;
    } else {
      // 新一轮的首个分片：先重置，不拼接上一轮终稿
      if (streamFinalizedRef.current) {
        streamBufferRef.current = '';
        streamFinalizedRef.current = false;
      }
      streamBufferRef.current += content;
    }
    setSubtitle(streamBufferRef.current);
  }, []);

  const handleFirewallStats = useCallback((data: LiveFirewallStatsData) => {
    const blocked = data.stats?.blocked;
    if (typeof blocked === 'number' && Number.isFinite(blocked)) {
      setBlockedCount(blocked);
    }
    // 降级标志：兼容 llm_degraded / degraded 两种键名，且 stats 内与帧顶层都识别；
    // 布尔型与计数型（> 0）两种下发形态等价（见 useLiveWebSocket.isFirewallDegraded）
    const flag =
      data.stats?.llm_degraded ??
      data.stats?.degraded ??
      data.llm_degraded ??
      data.degraded;
    if (typeof flag === 'boolean') {
      setDegraded(flag);
    } else if (typeof flag === 'number' && Number.isFinite(flag)) {
      setDegraded(flag > 0);
    }
  }, []);

  useLiveWebSocket({
    onDanmaku: handleDanmaku,
    onDanmakuRemoved: handleRemoved,
    onBite: handleBite,
    onStreamContent: handleStream,
    onGift: handleGift,
    onEnter: handleEnter,
    onFirewallStats: handleFirewallStats,
    onConnect: () => {
      hasConnectedRef.current = true;
      setStatus('connected');
    },
    onDisconnect: () => {
      setStatus(hasConnectedRef.current ? 'reconnecting' : 'connecting');
    },
    onError: () => {
      setStatus(hasConnectedRef.current ? 'reconnecting' : 'connecting');
    },
  });

  const handleTogglePaused = useCallback(() => {
    const next = !paused;
    setPaused(next);
    // 恢复滚动：把暂停期缓存的弹幕一次性并入渲染队列
    if (!next) {
      dispatch({ type: 'flush' });
    }
  }, [paused, setPaused]);

  const handleClear = useCallback(() => {
    dispatch({ type: 'clear' });
    setExitingIds([]);
  }, []);

  const handleToggleAlwaysOnTop = useCallback(() => {
    setAlwaysOnTop(!alwaysOnTop);
  }, [alwaysOnTop, setAlwaysOnTop]);

  const handleToggleClickThrough = useCallback(() => {
    setClickThrough((prev) => !prev);
  }, []);

  const handleHideWindow = useCallback(() => {
    // 用户主动隐藏：显隐记忆置 false，再经 IPC 切换窗口显隐
    setVisible(false);
    void window.electronAPI?.toggleDanmakuWindow();
  }, [setVisible]);

  // 连接正常但审核降级时优先显示降级态（未收到 firewall_stats 则维持原状态）
  const displayStatus: DanmakuConnectionStatus =
    status === 'connected' && degraded ? 'degraded' : status;

  return (
    <div className="flex h-full flex-col gap-2 bg-transparent p-2">
      <DanmakuToolbar
        status={displayStatus}
        paused={paused}
        alwaysOnTop={alwaysOnTop}
        clickThrough={clickThrough}
        backgroundOpacity={backgroundOpacity}
        onTogglePaused={handleTogglePaused}
        onClear={handleClear}
        onToggleAlwaysOnTop={handleToggleAlwaysOnTop}
        onToggleClickThrough={handleToggleClickThrough}
        onOpacityChange={setBackgroundOpacity}
        onHideWindow={handleHideWindow}
      />
      <div className="relative flex min-h-0 flex-1 flex-col">
        <DanmakuList
          items={feed.items}
          pendingCount={feed.pending.length}
          paused={paused}
          backgroundOpacity={backgroundOpacity}
          exitingIds={exitingIds}
          bites={bites}
        />

        {/* 拦截计数角标：数值随 firewall_stats 变化，未收到（0）时不显示 */}
        {blockedCount > 0 && (
          <div
            data-testid="danmaku-blocked-badge"
            className="glass-panel pointer-events-none absolute right-2 top-2 z-10 flex items-center gap-1 rounded-full px-2 py-0.5 text-[10px]"
            style={{ color: 'var(--color-warning)', border: '1px solid var(--color-warning)' }}
          >
            <ShieldAlert className="h-3 w-3" />
            {t('danmaku.blockedBadge', { count: blockedCount })}
          </div>
        )}

        {/* AI 回复字幕：底部固定层打字机（终稿与增量口径一致，不重复不丢字） */}
        <SubtitleDisplay
          text={subtitle}
          position="bottom"
          maxLines={3}
          fontSize={16}
          typingSpeed={30}
          background="var(--glass-bg-strong)"
          color="var(--color-text-primary)"
        />
      </div>
    </div>
  );
}
