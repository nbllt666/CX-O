/**
 * 直播 WebSocket 钩子（/ws/live）。
 *
 * 行为口径对齐 CX-O-Frontend useLiveWebSocket：
 * - 连接打开后发送 init（session_id）
 * - 指数退避自动重连（1s 起、×2、30s 封顶、±30% 抖动，8 次后停止并暴露断开态）
 * - 消息路由：danmaku / danmaku_removed / danmaku_bite / stream / response / gift /
 *   enter / firewall_stats / vad_status / asr_result / tts_sync / tts_tick / tts_end /
 *   interrupt / external_event
 * - sendAudio 二进制上行（ArrayBuffer）
 */
import { useCallback, useEffect, useRef, useState } from 'react';

import { getWsBaseUrl, withWsAuth } from '../api/base';
import { useWSTransport } from './ws/transport';

export interface LiveDanmakuData {
  /** 旧字段 id；保持既有消费者（如弹幕语音队列）的类型不变，缺失时由 toDanmakuItem 本地兜底 */
  id: string;
  /** 服务端稳定消息 id：撤回（danmaku_removed）以它为引用键，前端优先使用 */
  msg_id?: string;
  content: string;
  username?: string;
  color?: string;
  /** 服务端风险分 0-100（可选） */
  risk?: number;
}

/** danmaku_removed 帧：撤回某条已下发弹幕（按 msg_id 定位） */
export interface LiveDanmakuRemovedData {
  msg_id: string;
  reason?: string;
}

/** danmaku_bite 帧：蜜獾反击文案（角色口吻回怼，target_user 为被反击的用户） */
export interface LiveDanmakuBiteData {
  text: string;
  target_user?: string;
  ts?: number;
}

/** gift 帧：礼物（字段可能缺失，消费方必须容错） */
export interface LiveGiftData {
  user?: { username?: string };
  gift_name?: string;
  num?: number;
  [key: string]: unknown;
}

/** enter 帧：观众进入直播间 */
export interface LiveEnterData {
  user?: { username?: string };
  [key: string]: unknown;
}

/**
 * 审核降级标志的两种下发形态：布尔（`true`）或计数（`> 0` 即降级）。
 * 后端 `firewall_stats` 帧给 `stats.llm_degraded`，`/api/firewall/stats` 另给顶层 `degraded`，
 * 两处均按同一口径解析。
 */
type FirewallDegradedFlag = boolean | number | undefined;

/** firewall_stats 帧：审核统计（角标与降级态数据源） */
export interface LiveFirewallStatsData {
  stats?: {
    blocked?: number;
    /** LLM 审核降级标志（字段名兼容 llm_degraded / degraded 两种下发） */
    llm_degraded?: FirewallDegradedFlag;
    degraded?: FirewallDegradedFlag;
    [key: string]: unknown;
  };
  /** 降级标志的顶层口径（与 stats 内同名键等价） */
  llm_degraded?: FirewallDegradedFlag;
  degraded?: FirewallDegradedFlag;
  [key: string]: unknown;
}

function isDegradedValue(value: unknown): boolean {
  if (typeof value === 'boolean') return value;
  if (typeof value === 'number') return Number.isFinite(value) && value > 0;
  return false;
}

/**
 * 审核降级判定：`llm_degraded` / `degraded` 任一为真即降级。
 *
 * 同时识别 `stats.*` 与帧顶层两种位置（后端两种口径），并接受布尔与计数两种形态。
 */
export function isFirewallDegraded(data: LiveFirewallStatsData | null | undefined): boolean {
  if (!data) return false;
  const stats = data.stats ?? {};
  return (
    isDegradedValue(stats.llm_degraded) ||
    isDegradedValue(stats.degraded) ||
    isDegradedValue(data.llm_degraded) ||
    isDegradedValue(data.degraded)
  );
}

export interface TTSSyncData {
  playback_id: string;
  server_ts: number;
  text: string;
  duration: number;
}

export interface TTSTickData {
  playback_id: string;
  server_ts: number;
  position: number;
}

export interface TTSEndData {
  playback_id: string;
  server_ts: number;
}

/** ASR 打断判定命中（后端 live_client 推送 {"type":"interrupt"}） */
export interface LiveInterruptData {
  source: string;
  text?: string;
  decision?: unknown;
}

export interface LiveMessage {
  type: string;
  data?: {
    content?: string;
    text?: string;
    status?: string;
    is_speaking?: boolean;
    speech_probability?: number;
    speech_duration_ms?: number;
    /** 声纹：注册说话人标识（=注册名，仅注册命中带） */
    speaker_id?: string;
    /** 声纹：注册说话人名（未注册/伪名 spk_N 不带） */
    speaker_name?: string;
    [key: string]: unknown;
  };
  [key: string]: unknown;
}

/**
 * onStreamContent 的第二个参数：区分本次 content 的语义。
 *
 * - `final: false`：`stream` 事件的**增量分片**（后端 live_client 只推 delta，不是累计全文）
 * - `final: true`：`response` 事件的**整轮终稿**（可用于校准/覆盖累计结果）
 */
export interface StreamContentMeta {
  final: boolean;
}

export interface UseLiveWebSocketOptions {
  sessionId?: string;
  onDanmaku?: (data: LiveDanmakuData) => void;
  /** 服务端撤回某条弹幕（msg_id 未知时由消费方安全忽略） */
  onDanmakuRemoved?: (data: LiveDanmakuRemovedData) => void;
  /** 蜜獾反击文案 */
  onBite?: (data: LiveDanmakuBiteData) => void;
  onStreamContent?: (content: string, meta?: StreamContentMeta) => void;
  onGift?: (data: LiveGiftData) => void;
  onEnter?: (data: LiveEnterData) => void;
  /** 审核统计（拦截计数角标 / 降级态） */
  onFirewallStats?: (data: LiveFirewallStatsData) => void;
  onVadStatus?: (data: {
    status: string;
    speech_duration_ms: number;
    speech_probability?: number;
  }) => void;
  onASRResult?: (data: { text: string; is_final: boolean; speakerName?: string }) => void;
  onTTSSync?: (data: TTSSyncData) => void;
  onTTSTick?: (data: TTSTickData) => void;
  onTTSEnd?: (data: TTSEndData) => void;
  onInterrupt?: (data: LiveInterruptData) => void;
  onError?: (error: string) => void;
  onConnect?: () => void;
  onDisconnect?: () => void;
  onExternalEvent?: (data: { source: string; type: string; title: string; body: string }) => void;
}

export interface UseLiveWebSocketReturn {
  isConnected: boolean;
  /** 自动重连已达上限停止（连接已断开，等待页面可见/网络 online 或手动 reconnect） */
  reconnectExhausted: boolean;
  sendMessage: (message: Record<string, unknown>) => void;
  sendAudio: (audioData: ArrayBuffer) => void;
  disconnect: () => void;
  reconnect: () => void;
  connectionCount: number;
}

export function useLiveWebSocket(options: UseLiveWebSocketOptions = {}): UseLiveWebSocketReturn {
  const {
    sessionId,
    onDanmaku,
    onDanmakuRemoved,
    onBite,
    onStreamContent,
    onGift,
    onEnter,
    onFirewallStats,
    onVadStatus,
    onASRResult,
    onTTSSync,
    onTTSTick,
    onTTSEnd,
    onInterrupt,
    onError,
    onConnect,
    onDisconnect,
    onExternalEvent,
  } = options;

  const [connectionCount, setConnectionCount] = useState(0);

  const sessionIdRef = useRef(sessionId);
  const onDanmakuRef = useRef(onDanmaku);
  const onDanmakuRemovedRef = useRef(onDanmakuRemoved);
  const onBiteRef = useRef(onBite);
  const onStreamContentRef = useRef(onStreamContent);
  const onGiftRef = useRef(onGift);
  const onEnterRef = useRef(onEnter);
  const onFirewallStatsRef = useRef(onFirewallStats);
  const onVadStatusRef = useRef(onVadStatus);
  const onASRResultRef = useRef(onASRResult);
  const onTTSSyncRef = useRef(onTTSSync);
  const onTTSTickRef = useRef(onTTSTick);
  const onTTSEndRef = useRef(onTTSEnd);
  const onInterruptRef = useRef(onInterrupt);
  const onErrorRef = useRef(onError);
  const onConnectRef = useRef(onConnect);
  const onDisconnectRef = useRef(onDisconnect);
  const onExternalEventRef = useRef(onExternalEvent);

  useEffect(() => {
    // M3：sessionIdRef 的同步移入下方专用 effect（先比较后赋值）。
    // 旧实现本 effect 每次渲染先把 sessionIdRef 同步为新值，导致守卫 effect
    // 的比较恒为 false 成死分支，sessionId 变更永远不触发重连。
    onDanmakuRef.current = onDanmaku;
    onDanmakuRemovedRef.current = onDanmakuRemoved;
    onBiteRef.current = onBite;
    onStreamContentRef.current = onStreamContent;
    onGiftRef.current = onGift;
    onEnterRef.current = onEnter;
    onFirewallStatsRef.current = onFirewallStats;
    onVadStatusRef.current = onVadStatus;
    onASRResultRef.current = onASRResult;
    onTTSSyncRef.current = onTTSSync;
    onTTSTickRef.current = onTTSTick;
    onTTSEndRef.current = onTTSEnd;
    onInterruptRef.current = onInterrupt;
    onErrorRef.current = onError;
    onConnectRef.current = onConnect;
    onDisconnectRef.current = onDisconnect;
    onExternalEventRef.current = onExternalEvent;
  });

  // 消息路由：transport 不解析 JSON，caller 负责解析 + 路由。ArrayBuffer 消息忽略。
  const handleMessage = useCallback((event: MessageEvent) => {
    try {
      if (event.data instanceof ArrayBuffer) {
        return;
      }

      const data: LiveMessage = JSON.parse(event.data as string);

      switch (data.type) {
        case 'danmaku':
          if (data.data && onDanmakuRef.current) {
            onDanmakuRef.current(data.data as unknown as LiveDanmakuData);
          }
          break;
        case 'danmaku_removed': {
          // 撤回：msg_id 缺失视为非法帧直接忽略（消费方无需再判空）
          const payload = data.data as { msg_id?: unknown; reason?: unknown } | undefined;
          const msgId = typeof payload?.msg_id === 'string' ? payload.msg_id : '';
          if (msgId && onDanmakuRemovedRef.current) {
            onDanmakuRemovedRef.current({
              msg_id: msgId,
              reason: typeof payload?.reason === 'string' ? payload.reason : undefined,
            });
          }
          break;
        }
        case 'danmaku_bite': {
          // 蜜獾反击：text 为必填语义，空文案不回调（后端有静态兜底，前端不渲染空气泡）
          const payload = data.data as
            | { text?: unknown; target_user?: unknown; ts?: unknown }
            | undefined;
          const text = typeof payload?.text === 'string' ? payload.text : '';
          if (text && onBiteRef.current) {
            onBiteRef.current({
              text,
              target_user:
                typeof payload?.target_user === 'string' ? payload.target_user : undefined,
              ts: typeof payload?.ts === 'number' ? payload.ts : undefined,
            });
          }
          break;
        }
        case 'firewall_stats': {
          const raw = (data.data ?? {}) as unknown as LiveFirewallStatsData;
          // 降级口径归一：无论后端下发 stats.llm_degraded 还是顶层 degraded，
          // 都在此统一折算为顶层布尔 degraded，消费方（弹幕页 / 防火墙页）只读一个字段。
          const payload: LiveFirewallStatsData = {
            ...raw,
            degraded: isFirewallDegraded(raw),
          };
          if (onFirewallStatsRef.current) {
            onFirewallStatsRef.current(payload);
          }
          // 同时以 window CustomEvent 广播：管理页（FirewallPage）不持有 /ws/live 连接，
          // 以此解耦订阅增量刷新统计（detail 为 `{stats:{...}}`，订阅方兼容裸统计对象）。
          if (typeof window !== 'undefined') {
            window.dispatchEvent(new CustomEvent('firewall_stats', { detail: payload }));
          }
          break;
        }
        case 'stream':
          // stream 为增量分片（后端 live_client 逐块推 delta），调用方需自行累加
          if (data.data?.content && onStreamContentRef.current) {
            onStreamContentRef.current(data.data.content, { final: false });
          }
          break;
        case 'response':
          // response 为本轮回复终稿（整段全文），调用方可用它覆盖累计结果
          if (data.data?.content && onStreamContentRef.current) {
            onStreamContentRef.current(data.data.content as string, { final: true });
          }
          break;
        case 'gift':
          if (data.data && onGiftRef.current) {
            onGiftRef.current(data.data as unknown as LiveGiftData);
          }
          break;
        case 'enter':
          if (onEnterRef.current) {
            onEnterRef.current((data.data || {}) as unknown as LiveEnterData);
          }
          break;
        case 'vad_status':
          if (data.data && onVadStatusRef.current) {
            onVadStatusRef.current({
              status: String(data.data.status || ''),
              speech_duration_ms: Number(data.data.speech_duration_ms || 0),
              speech_probability: Number(data.data.speech_probability || 0),
            });
          }
          break;
        case 'asr_result':
          if (data.data && onASRResultRef.current) {
            // 终结判定用服务端显式字段（is_final/end），不再用 VAD 说话态（is_speaking）反推；
            // 两者均缺省时按「未终结」（中途结果）处理。
            const explicitFinal =
              typeof data.data.is_final === 'boolean' ? data.data.is_final : data.data.end === true;
            onASRResultRef.current({
              text: String(data.data.text || ''),
              is_final: explicitFinal,
              speakerName: (data.data.speaker_name as string) || '',
            });
          }
          break;
        case 'tts_sync':
          if (data.data && onTTSSyncRef.current) {
            onTTSSyncRef.current(data.data as unknown as TTSSyncData);
          }
          break;
        case 'tts_tick':
          if (data.data && onTTSTickRef.current) {
            onTTSTickRef.current(data.data as unknown as TTSTickData);
          }
          break;
        case 'tts_end':
          if (data.data && onTTSEndRef.current) {
            onTTSEndRef.current(data.data as unknown as TTSEndData);
          }
          break;
        case 'interrupt':
          // ASR 打断判定命中：与 tts_end 同口径透传给使用方，由使用方
          // 终止当前播报并清空播放队列（hook 本身不持有 TTS 播放状态）。
          if (data.data && onInterruptRef.current) {
            onInterruptRef.current(data.data as unknown as LiveInterruptData);
          }
          break;
        case 'external_event':
          if (onExternalEventRef.current && data.data) {
            onExternalEventRef.current(
              data.data as { source: string; type: string; title: string; body: string },
            );
          }
          break;
        default:
          break;
      }
    } catch (e) {
      console.error('[LiveWS] Failed to parse message:', e);
    }
  }, []);

  // Transport：URL 构造 + 实例化 + 指数退避重连（与 /ws 同口径）；业务逻辑经回调注入。
  const {
    wsRef,
    isConnected,
    reconnectExhausted,
    disconnect: transportDisconnect,
    reconnect: transportReconnect,
  } = useWSTransport({
    urlBuilder: () => withWsAuth(`${getWsBaseUrl()}/ws/live${sessionId ? `?session_id=${encodeURIComponent(sessionId)}` : ''}`),
    binaryType: 'arraybuffer',
    // 指数退避 + 抖动 + 上限（1s 起、×2、30s 封顶、±30%、8 次后停止）
    reconnect: { strategy: 'backoff' },
    onOpen: (ws) => {
      setConnectionCount((prev) => prev + 1);
      onConnectRef.current?.();
      ws.send(JSON.stringify({ type: 'init', data: { session_id: sessionIdRef.current } }));
    },
    onClose: () => {
      // 服务端主动关闭时清理（手动 disconnect 走 wrapper 的 cleanup）
      setConnectionCount((prev) => Math.max(0, prev - 1));
      onDisconnectRef.current?.();
    },
    onError: (error) => {
      console.error('[LiveWS] Error:', error);
      onErrorRef.current?.(error);
    },
    onMessage: handleMessage,
  });

  // 手动 disconnect：transport 会 null 化 onclose（防止自动重连），
  // 所以 onClose 回调不会触发，需在此显式清理业务状态。
  const disconnect = useCallback(() => {
    transportDisconnect();
    // onClose 回调不触发 → connectionCount 不会自减，这里显式清零，后续重连从 0 起算
    setConnectionCount(0);
  }, [transportDisconnect, setConnectionCount]);

  const reconnect = useCallback(() => {
    // B7：transportReconnect 内部走 disconnect（onclose 被 null 化，业务 onClose 不触发），
    // connectionCount 只增不减 → 与手动 disconnect 同口径先显式归零，新连接 onOpen 从 0 起算
    setConnectionCount(0);
    transportReconnect();
  }, [transportReconnect, setConnectionCount]);

  const sendMessage = useCallback(
    (message: Record<string, unknown>) => {
      if (wsRef.current?.readyState === WebSocket.OPEN) {
        wsRef.current.send(JSON.stringify(message));
      } else {
        console.warn('[LiveWS] Cannot send: not connected');
      }
    },
    [wsRef],
  );

  const sendAudio = useCallback(
    (audioData: ArrayBuffer) => {
      if (wsRef.current?.readyState === WebSocket.OPEN) {
        wsRef.current.send(audioData);
      }
    },
    [wsRef],
  );

  // M3：sessionIdRef 同步与守卫合并进同一 effect——先取 prev 值比较再赋新值，
  // 相等不动作、不等则断开重连（urlBuilder ref 已由 transport 的 ref sync 更新）。
  // 走上方 reconnect wrapper（B7：先归零 connectionCount 再 transportReconnect）
  useEffect(() => {
    const prevSessionId = sessionIdRef.current;
    if (prevSessionId !== sessionId) {
      sessionIdRef.current = sessionId;
      reconnect();
    }
  }, [sessionId, reconnect]);

  return {
    isConnected,
    reconnectExhausted,
    sendMessage,
    sendAudio,
    disconnect,
    reconnect,
    connectionCount,
  };
}

export default useLiveWebSocket;
