/**
 * WebSocket 传输层公共工厂。
 *
 * useWebSocket / useLiveWebSocket 的共同传输逻辑：
 * - URL 构造 + WebSocket 实例化
 * - connect/disconnect/reconnect 生命周期
 * - ref 同步 caller-provided 回调（避免 stale closure）
 * - 可选自动重连：none / fixed / exponential（legacy，无上限）/ backoff（指数退避 + 抖动 + 上限）
 * - send 返回 boolean 让 caller 决定如何处理未连接场景
 *
 * 不负责：
 * - 消息路由（caller 在 onMessage 里自行 switch/case）
 * - 心跳 ping（caller 在 onOpen 里启动自己的 ping interval）
 * - 业务初始化消息（caller 在 onOpen 里发自己的 init/config）
 * - connectionCount 等业务状态（caller 自行维护）
 *
 * 手动 disconnect 时 null 化 onclose 用于防止自动重连钩子——
 * 原生 ws.close() 不会同步触发 onclose（浏览器在下一个事件循环才触发），
 * 因此 manual disconnect 不会触发 onClose 回调，这是预期行为。
 *
 * 重连风暴防护（backoff 策略）：
 * - 延迟 = min(baseDelay * factor^attempt, maxDelay) 再叠加 ±jitterRatio 抖动，
 *   抖动后仍以 maxDelay 封顶（上限不被抖动放大）；
 * - 连续失败达到 maxAttempts 后停止自动重连，置 reconnectExhausted=true 并经 onError
 *   通道通知一次（不静默），等页面恢复可见 / 网络 online 时再重试；
 * - 连接成功（onopen）后计数与 exhausted 状态一起复位。
 * 说明：fixed / exponential 为 legacy 策略，无次数上限（仅保留给单测与历史调用方）。
 */
import { useCallback, useEffect, useRef, useState } from 'react';
import type { MutableRefObject } from 'react';

export type WsUrlBuilder = () => string;

/**
 * 指数退避 + 抖动 + 上限策略。
 *
 * attempt 为「第几次重连」（0 起算）：0→baseDelay，1→baseDelay*factor，……
 * 延迟序列（默认参数）：1000 / 2000 / 4000 / 8000 / 16000 / 30000 / 30000 / 30000，
 * 每次叠加 ±30% 抖动后仍以 maxDelay 封顶；满 maxAttempts 次后停止自动重连。
 */
export interface BackoffReconnectStrategy {
  strategy: 'backoff';
  /** 首次重连基础延迟（ms）。默认 1000 */
  baseDelay?: number;
  /** 延迟倍率。默认 2 */
  factor?: number;
  /** 单次延迟上限（ms，抖动后仍以此封顶）。默认 30000 */
  maxDelay?: number;
  /** 抖动比例（±）。默认 0.3 即 ±30% */
  jitterRatio?: number;
  /** 连续失败重连次数上限，达到后停止自动重连。默认 8 */
  maxAttempts?: number;
  /** 随机源注入（单测确定化用）。默认 Math.random */
  random?: () => number;
}

export type ReconnectStrategy =
  | { strategy: 'none' }
  | { strategy: 'fixed'; delay: number }
  | { strategy: 'exponential'; delays: number[] }
  | BackoffReconnectStrategy;

/** backoff 策略默认参数（两条 WS 连接共用同一套口径） */
export const DEFAULT_BACKOFF = {
  baseDelay: 1000,
  factor: 2,
  maxDelay: 30000,
  jitterRatio: 0.3,
  maxAttempts: 8,
} as const;

/**
 * 计算第 attempt 次重连的延迟（ms）。
 *
 * 纯函数，供传输层与单测共用：先按倍率增长并以 maxDelay 封顶，
 * 再叠加 ±jitterRatio 抖动，最终仍 clamp 到 [0, maxDelay]。
 */
export function computeBackoffDelay(strategy: BackoffReconnectStrategy, attempt: number): number {
  const baseDelay = strategy.baseDelay ?? DEFAULT_BACKOFF.baseDelay;
  const factor = strategy.factor ?? DEFAULT_BACKOFF.factor;
  const maxDelay = strategy.maxDelay ?? DEFAULT_BACKOFF.maxDelay;
  const jitterRatio = strategy.jitterRatio ?? DEFAULT_BACKOFF.jitterRatio;
  const random = strategy.random ?? Math.random;

  const raw = Math.min(baseDelay * Math.pow(factor, Math.max(0, attempt)), maxDelay);
  const jitter = raw * jitterRatio * (2 * random() - 1);
  return Math.max(0, Math.min(maxDelay, Math.round(raw + jitter)));
}

export interface UseWSTransportOptions {
  urlBuilder: WsUrlBuilder;
  binaryType?: 'arraybuffer' | 'blob';
  reconnect?: ReconnectStrategy;
  /** false 时 transport 不在 mount 时自动连接；之后翻转为 true 才连接。默认 true */
  enabled?: boolean;
  onOpen?: (ws: WebSocket) => void;
  onClose?: () => void;
  onError?: (error: string) => void;
  onMessage?: (event: MessageEvent) => void;
}

export interface UseWSTransportReturn {
  wsRef: MutableRefObject<WebSocket | null>;
  isConnected: boolean;
  /** 自动重连已按上限停止（已断开且不再自动恢复，需页面可见/网络 online 或手动 reconnect） */
  reconnectExhausted: boolean;
  connect: () => void;
  disconnect: () => void;
  reconnect: () => void;
  send: (data: string | ArrayBuffer) => boolean;
}

export function useWSTransport(options: UseWSTransportOptions): UseWSTransportReturn {
  const {
    urlBuilder,
    binaryType = 'arraybuffer',
    reconnect: reconnectStrategy = { strategy: 'none' },
    enabled = true,
    onOpen,
    onClose,
    onError,
    onMessage,
  } = options;

  const wsRef = useRef<WebSocket | null>(null);
  const reconnectTimeoutRef = useRef<number | null>(null);
  const reconnectAttemptsRef = useRef(0);
  const isUnmountedRef = useRef(false);
  const [isConnected, setIsConnected] = useState(false);
  // exhausted 需要 ref 镜像：重连调度与 visibility/online 监听都在闭包里读取，
  // 只用 state 会读到上一次渲染的陈旧值。
  const exhaustedRef = useRef(false);
  const exhaustedNotifiedRef = useRef(false);
  const [reconnectExhausted, setReconnectExhausted] = useState(false);

  const onOpenRef = useRef(onOpen);
  const onCloseRef = useRef(onClose);
  const onErrorRef = useRef(onError);
  const onMessageRef = useRef(onMessage);

  useEffect(() => {
    onOpenRef.current = onOpen;
    onCloseRef.current = onClose;
    onErrorRef.current = onError;
    onMessageRef.current = onMessage;
  });

  const urlBuilderRef = useRef(urlBuilder);
  const binaryTypeRef = useRef(binaryType);
  const reconnectRef = useRef(reconnectStrategy);
  const enabledRef = useRef(enabled);

  useEffect(() => {
    urlBuilderRef.current = urlBuilder;
    binaryTypeRef.current = binaryType;
    reconnectRef.current = reconnectStrategy;
    enabledRef.current = enabled;
  });

  /** 进入「自动重连已停止」态：置标志 + 经 onError 通道通知一次（不静默） */
  const markExhausted = useCallback(() => {
    exhaustedRef.current = true;
    setReconnectExhausted(true);
    if (exhaustedNotifiedRef.current) return;
    exhaustedNotifiedRef.current = true;
    console.warn('[WSTransport] auto-reconnect stopped: attempts exhausted');
    onErrorRef.current?.('WebSocket auto-reconnect stopped after max attempts');
  }, []);

  /** 复位 exhausted 态（连接成功 / 手动断开 / 手动重连 / 恢复重试时调用） */
  const clearExhausted = useCallback(() => {
    exhaustedRef.current = false;
    exhaustedNotifiedRef.current = false;
    setReconnectExhausted(false);
  }, []);

  /**
   * 计算下一次重连延迟并自增失败计数；返回 null 表示不调度。
   *
   * - none：不重连（手动断开语义，不得置 exhausted）
   * - backoff：达到 maxAttempts 视为耗尽 → 停止调度并暴露「已断开」状态
   * - fixed / exponential：legacy 行为（无上限）
   */
  const nextReconnectDelay = useCallback((): number | null => {
    const r = reconnectRef.current;
    if (r.strategy === 'none') return null;

    const attempt = reconnectAttemptsRef.current;

    if (r.strategy === 'backoff') {
      const maxAttempts = r.maxAttempts ?? DEFAULT_BACKOFF.maxAttempts;
      if (attempt >= maxAttempts) {
        markExhausted();
        return null;
      }
      reconnectAttemptsRef.current = attempt + 1;
      return computeBackoffDelay(r, attempt);
    }

    reconnectAttemptsRef.current = attempt + 1;
    if (r.strategy === 'fixed') return r.delay;
    // 防御空数组：r.delays[-1] 会返回 undefined（undefined!==null → ~0ms 重连风暴），回退安全默认
    if (r.delays.length === 0) return 1000;
    return r.delays[Math.min(attempt, r.delays.length - 1)];
  }, [markExhausted]);

  const disconnect = useCallback(() => {
    if (reconnectTimeoutRef.current) {
      clearTimeout(reconnectTimeoutRef.current);
      reconnectTimeoutRef.current = null;
    }
    if (wsRef.current) {
      const ws = wsRef.current;
      wsRef.current = null;
      // 旧连接已排队的消息/错误也不能继续投递给新会话的回调。
      ws.onopen = null;
      ws.onclose = null;
      ws.onerror = null;
      ws.onmessage = null;
      ws.close();
    }
    setIsConnected(false);
    // 手动断开是显式意图：清掉 exhausted 态，避免之后 visibility/online 事件
    // 把「用户主动断开」误判成「等待恢复」而自动重连。
    clearExhausted();
  }, [clearExhausted]);

  const connect = useCallback(() => {
    // 防重入：socket 处于 OPEN / CONNECTING / CLOSING 时直接返回。
    // L6 补 CLOSING 拦截：半关闭期间新建会让新旧两个 socket 短暂并存，
    // 迟到的旧 onclose 会污染新连接状态并重复调度重连；CLOSING 完成后由
    // 自身 onclose 统一走「置空 + 重连调度」路径，闭环收敛无需外部补建。
    const current = wsRef.current;
    if (
      current !== null &&
      (current.readyState === WebSocket.OPEN ||
        current.readyState === WebSocket.CONNECTING ||
        current.readyState === WebSocket.CLOSING)
    ) {
      return;
    }

    try {
      // D11: urlBuilder 构造在 try 内——urlBuilder 抛异常（如配置缺失）时走
      // 与 new WebSocket 同步失败一致的 catch 路径，而非异常冒泡中断调用方
      const url = urlBuilderRef.current();
      const ws = new WebSocket(url);
      wsRef.current = ws;
      ws.binaryType = binaryTypeRef.current;

      ws.onopen = () => {
        if (isUnmountedRef.current || wsRef.current !== ws) return;
        setIsConnected(true);
        // 连接成功即复位退避阶梯与 exhausted 态：下次断线重新从 baseDelay 起算
        reconnectAttemptsRef.current = 0;
        clearExhausted();
        onOpenRef.current?.(ws);
      };

      ws.onclose = () => {
        if (isUnmountedRef.current) return;
        // L6：仅当 wsRef 仍指向本次关闭的 socket 时才走清理路径。
        // 迟到的旧 socket close 事件（如 connect 守卫修复前 CLOSING 窗口新建的后继连接）
        // 不得 setIsConnected(false)、不得触发业务 onClose、不得重复调度重连——
        // 否则会把已建立的新连接误报为断开，并叠加一层重连定时器。
        if (wsRef.current !== ws) return;
        wsRef.current = null;
        setIsConnected(false);
        onCloseRef.current?.();

        const delay = nextReconnectDelay();
        if (delay !== null) {
          reconnectTimeoutRef.current = window.setTimeout(() => {
            // 定时器已兑现：清空 ref，否则「是否仍有排定重连」判定会永远为 true
            reconnectTimeoutRef.current = null;
            connect();
          }, delay);
        }
      };

      ws.onerror = () => {
        if (isUnmountedRef.current || wsRef.current !== ws) return;
        onErrorRef.current?.('WebSocket connection error');
      };

      ws.onmessage = (event) => {
        if (isUnmountedRef.current || wsRef.current !== ws) return;
        onMessageRef.current?.(event);
      };
    } catch (e) {
      console.error('[WSTransport] Failed to create WebSocket:', e);
      onErrorRef.current?.('Failed to create WebSocket connection');
      // D11: 同步失败路径与 onclose 对齐——状态复位 false，并按既有退避策略
      // 调度重连；否则 urlBuilder 抛异常 / 构造失败会让连接静默死掉不再恢复。
      setIsConnected(false);
      const delay = nextReconnectDelay();
      if (delay !== null) {
        reconnectTimeoutRef.current = window.setTimeout(() => {
          reconnectTimeoutRef.current = null;
          connect();
        }, delay);
      }
    }
  }, [nextReconnectDelay]);

  const reconnect = useCallback(() => {
    disconnect();
    reconnectAttemptsRef.current = 0;
    // 不复位 isUnmountedRef：卸载后不得再重连（复位会破坏卸载防护，卸载后仍触发连接）
    reconnectTimeoutRef.current = window.setTimeout(() => {
      // H8: 卸载后不再建连（防御卸载与重连调度交错的极端时序）
      if (isUnmountedRef.current) return;
      void connect();
    }, 50);
  }, [disconnect, connect]);

  /**
   * 恢复重试：仅当自动重连已耗尽停止、且当前无连接/无排定定时器时立即重试一次。
   *
   * 触发源：页面 visibilitychange 恢复可见、网络 online 事件。
   * 计数一并归零——恢复网络后应重新走完整退避阶梯，而不是「再失败一次就永久放弃」。
   */
  const retryAfterExhaustion = useCallback(() => {
    if (isUnmountedRef.current) return;
    if (!exhaustedRef.current) return;
    if (wsRef.current !== null || reconnectTimeoutRef.current !== null) return;
    clearExhausted();
    reconnectAttemptsRef.current = 0;
    connect();
  }, [clearExhausted, connect]);

  // 断线恢复闸门：自动重连耗尽后不再有定时器，若用户切回页面或网络恢复仍不自愈，
  // 连接会永久停留在断开态。此处补两次「立即重试一次」的时机。
  useEffect(() => {
    if (typeof document === 'undefined' || typeof window === 'undefined') return;

    const handleVisibilityChange = () => {
      if (document.visibilityState === 'visible') retryAfterExhaustion();
    };
    document.addEventListener('visibilitychange', handleVisibilityChange);
    window.addEventListener('online', retryAfterExhaustion);
    return () => {
      document.removeEventListener('visibilitychange', handleVisibilityChange);
      window.removeEventListener('online', retryAfterExhaustion);
    };
  }, [retryAfterExhaustion]);

  const send = useCallback((data: string | ArrayBuffer): boolean => {
    if (wsRef.current?.readyState === WebSocket.OPEN) {
      wsRef.current.send(data);
      return true;
    }
    return false;
  }, []);

  // Mount/unmount：enabled 时自动连接；卸载时总是断开。
  // enabledRef.current 作为初始连接闸门——caller 可传 `enabled: !!agentId`
  // 避免空 agentId 时连接。
  useEffect(() => {
    isUnmountedRef.current = false;
    if (enabledRef.current) {
      connect();
    }
    return () => {
      isUnmountedRef.current = true;
      disconnect();
    };
  }, [connect, disconnect]);

  // enabled false→true 转换：未连接时连接。
  //（true→false 不自动断开；caller 显式控制 disconnect。）
  useEffect(() => {
    if (enabled && wsRef.current === null && !isUnmountedRef.current) {
      connect();
    }
  }, [enabled, connect]);

  return {
    wsRef,
    isConnected,
    reconnectExhausted,
    connect,
    disconnect,
    reconnect,
    send,
  };
}
