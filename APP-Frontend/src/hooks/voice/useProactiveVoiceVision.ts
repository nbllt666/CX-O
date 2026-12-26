/**
 * useProactiveVoiceVision — 全双工语音主动视觉抓帧 helper（Task 6）。
 *
 * 链路：双流事件 vad_status(speech_start) → 抓帧（屏幕优先，回落摄像头）
 *       → sendDualStream({ visionFrame })（useWebSocket 映射为 data.vision_frame）。
 *
 * 约束（spec §2.C2）：
 * - 前端参数常量（不进后端配置）：PROACTIVE_PREFER_SOURCE="screen"、
 *   PROACTIVE_CAPTURE_GUARD_MS=800（去抖窗口）；
 * - enabled 为前端第一道门控（由调用方传入 visionEnabled && (screenActive || cameraActive)），
 *   false 时完全监听旁路：不抓帧、不发送；
 * - 同一 utterance_seq 只发 1 帧；未收到 utterance_seq 时按「一次 speech_start 成一帧」处理，
 *   且发送的 vision_frame 省略 utterance_seq 字段；
 * - 抓帧/编码/发送均为异步，不阻塞调用方消息循环；失败仅 console.warn + 计数，绝不抛异常；
 * - 不触碰既有 sendFrame / useFrameSender / /api/chat/stream 链路（本 hook 仅作为可独立复用的 helper）。
 * - 卸载 / enabled 翻转时通过 mounted + epoch 守卫丢弃在途异步抓帧结果，避免卸载后发送。
 */
import { useCallback, useEffect, useRef } from 'react';

import { useCaptureStore } from '../../store/captureStore';
import { useVideoCapture } from '../capture/useVideoCapture';
import type { CaptureSourceKind } from '../capture/useVideoCapture';
import type { DualStreamPayload, VisionFramePayload } from '../useWebSocket';

/** 前端抓帧优先来源：屏幕优先（无帧/失败回落摄像头） */
export const PROACTIVE_PREFER_SOURCE = 'screen' as const;

/** 前端触发去抖窗口（ms）：距上次触发不足该值时忽略新的 speech_start */
export const PROACTIVE_CAPTURE_GUARD_MS = 800;

/** 抓帧来源顺序：优先 PROACTIVE_PREFER_SOURCE，回落另一来源 */
const CAPTURE_SOURCES: readonly CaptureSourceKind[] =
  PROACTIVE_PREFER_SOURCE === 'screen' ? ['screen', 'camera'] : ['camera', 'screen'];

/** 合法视觉帧前缀（与服务端 accept_vision_frame 校验口径一致） */
const DATA_IMAGE_PREFIX = 'data:image/';

/** 向 useWebSocket 转发的双流事件（仅消费 vad_status；其余类型忽略） */
export interface DualStreamEventLike {
  type?: string;
  action?: string;
  status?: string;
  data?: unknown;
  [key: string]: unknown;
}

/** 抓帧函数：返回 data:image/... 字符串或 null（同步/异步实现均可） */
export type ProactiveVisionCaptureFrame = (
  source: CaptureSourceKind,
) => Promise<string | null> | string | null;

export interface ProactiveVisionStats {
  /** 通过门控/去抖/seq 去重后实际启动抓帧的次数 */
  triggered: number;
  /** 成功发送 vision_frame 的次数 */
  sent: number;
  /** 无帧/发送失败/未注入发送器的次数 */
  failed: number;
  /** 被门控关闭、去抖窗口或同 seq 去重忽略的次数 */
  skipped: number;
}

export interface UseProactiveVoiceVisionOptions {
  /** 前端门控：visionEnabled && (screenActive || cameraActive)；false 时不抓帧不发送 */
  enabled: boolean;
  /** 发送双流消息（通常注入 useWebSocket().sendDualStream）；未注入时仅告警不发送 */
  sendDualStream?: (payload: DualStreamPayload) => void;
  /** 抓帧实现（默认复用 useVideoCapture 与 captureStore 开关）；测试可注入替身 */
  captureFrame?: ProactiveVisionCaptureFrame;
  /**
   * 事件订阅器（可选）：hook 挂载时注册监听器接收 vad_status 事件，
   * 返回值作为取消订阅函数在卸载/变更时调用。
   * 也可不注入而由上层经返回的 handleDualStreamEvent 转发（兼容 useWebSocket onMessage）。
   */
  subscribeDualStreamEvents?: (
    listener: (event: DualStreamEventLike) => void,
  ) => (() => void) | void;
}

export interface UseProactiveVoiceVisionReturn {
  /** 上层转发双流事件（如 useWebSocket onMessage 收到的 vad_status）的统一入口 */
  handleDualStreamEvent: (event: DualStreamEventLike) => void;
  /** 运行期计数（稳定对象引用，随事件原地递增） */
  stats: ProactiveVisionStats;
}

/**
 * 解析 speech_start：仅接受 vad_status（或未带类型标识但 status=speech_start）事件。
 * 返回 {} 表示 speech_start 但无 utterance_seq；返回带 utteranceSeq 表示已携带；非 speech_start 返回 null。
 */
function extractSpeechStart(
  event: DualStreamEventLike | null | undefined,
): { utteranceSeq?: number } | null {
  if (!event || typeof event !== 'object') return null;
  const kind = `${event.type ?? ''} ${event.action ?? ''}`.trim();
  if (kind && !kind.includes('vad_status')) return null;

  let data: Record<string, unknown> = {};
  const rawData = event.data;
  if (typeof rawData === 'string') {
    try {
      const parsed: unknown = JSON.parse(rawData);
      if (parsed && typeof parsed === 'object') {
        data = parsed as Record<string, unknown>;
      }
    } catch {
      data = {};
    }
  } else if (rawData && typeof rawData === 'object') {
    data = rawData as Record<string, unknown>;
  }

  const status = String(data.status ?? event.status ?? '');
  if (status !== 'speech_start') return null;

  const rawSeq = data.utterance_seq ?? event.utterance_seq;
  const utteranceSeq =
    typeof rawSeq === 'number' && Number.isFinite(rawSeq) ? rawSeq : undefined;
  return utteranceSeq === undefined ? {} : { utteranceSeq };
}

interface CapturedFrame {
  source: CaptureSourceKind;
  image: string;
}

/**
 * 按来源优先级抓帧：首发来源失败/返回 null/非法帧 → 回落另一来源；均无 → null。
 * 任何抓帧异常仅告警不抛出。
 */
async function captureFrameWithFallback(
  capture: ProactiveVisionCaptureFrame,
): Promise<CapturedFrame | null> {
  for (const source of CAPTURE_SOURCES) {
    let raw: string | null;
    try {
      raw = await capture(source);
    } catch (err) {
      console.warn(`[useProactiveVoiceVision] ${source} 抓帧异常:`, err);
      continue;
    }
    if (typeof raw === 'string' && raw.startsWith(DATA_IMAGE_PREFIX)) {
      return { source, image: raw };
    }
    if (typeof raw === 'string' && raw.length > 0) {
      console.warn(`[useProactiveVoiceVision] ${source} 返回非 data:image 帧，忽略`);
    }
  }
  return null;
}

export function useProactiveVoiceVision({
  enabled,
  sendDualStream,
  captureFrame,
  subscribeDualStreamEvents,
}: UseProactiveVoiceVisionOptions): UseProactiveVoiceVisionReturn {
  const statsRef = useRef<ProactiveVisionStats>({
    triggered: 0,
    sent: 0,
    failed: 0,
    skipped: 0,
  });

  const mountedRef = useRef(true);
  // 异步代际：卸载 / enabled 翻转时自增，在途抓帧完成后校验代际丢弃回写
  const epochRef = useRef(0);
  const enabledRef = useRef(enabled);
  enabledRef.current = enabled;
  const sendDualStreamRef = useRef(sendDualStream);
  sendDualStreamRef.current = sendDualStream;
  const captureFrameRef = useRef(captureFrame);
  captureFrameRef.current = captureFrame;

  const lastTriggerAtRef = useRef<number | null>(null);
  const handledSeqsRef = useRef<Set<number>>(new Set());

  // 默认抓帧：复用仓库既有的 useVideoCapture（与 captureStore 采集开关联动），
  // 不新造另一套捕获逻辑。调用方注入 captureFrame 时内部采集恒不激活，
  // 避免额外触发 getDisplayMedia / getUserMedia 权限弹窗或重复采集流。
  const screenActive = useCaptureStore((s) => s.screenActive);
  const cameraActive = useCaptureStore((s) => s.cameraActive);
  const useInternalScreen = !captureFrame && enabled && screenActive;
  const useInternalCamera = !captureFrame && enabled && cameraActive;
  const screenCapture = useVideoCapture({
    kind: 'screen',
    active: useInternalScreen,
    onError: (kind) => console.warn(`[useProactiveVoiceVision] ${kind} 采集启动失败`),
  });
  const cameraCapture = useVideoCapture({
    kind: 'camera',
    active: useInternalCamera,
    onError: (kind) => console.warn(`[useProactiveVoiceVision] ${kind} 采集启动失败`),
  });
  const screenCaptureFrame = screenCapture.captureFrame;
  const cameraCaptureFrame = cameraCapture.captureFrame;
  const defaultCaptureFrame = useCallback(async (source: CaptureSourceKind): Promise<string | null> => {
    return source === 'screen' ? screenCaptureFrame() : cameraCaptureFrame();
  }, [screenCaptureFrame, cameraCaptureFrame]);

  // 卸载守卫：作废在途异步操作，避免卸载后仍发送
  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      epochRef.current += 1;
    };
  }, []);

  // enabled 翻转（含关闭/重启）时作废在途抓帧结果，保证关闭后不发送旧帧
  useEffect(() => {
    epochRef.current += 1;
    return () => {
      epochRef.current += 1;
    };
  }, [enabled]);

  const handleDualStreamEvent = useCallback(
    (event: DualStreamEventLike) => {
      if (!enabledRef.current) {
        statsRef.current.skipped += 1;
        return;
      }
      const parsed = extractSpeechStart(event);
      if (!parsed) return;

      const now = Date.now();
      const last = lastTriggerAtRef.current;
      // 去抖窗口内忽略（距上次触发 < PROACTIVE_CAPTURE_GUARD_MS）
      if (last !== null && now - last < PROACTIVE_CAPTURE_GUARD_MS) {
        statsRef.current.skipped += 1;
        return;
      }
      const utteranceSeq = parsed.utteranceSeq;
      if (utteranceSeq !== undefined) {
        // 同一 utterance_seq 只发 1 帧（触发即登记，防止并发重复抓帧）
        if (handledSeqsRef.current.has(utteranceSeq)) {
          statsRef.current.skipped += 1;
          return;
        }
        handledSeqsRef.current.add(utteranceSeq);
      }
      lastTriggerAtRef.current = now;
      statsRef.current.triggered += 1;

      const epoch = epochRef.current;
      const capture = captureFrameRef.current ?? defaultCaptureFrame;
      const sendFn = sendDualStreamRef.current;

      // 异步抓帧 + 发送，不阻塞调用方消息循环
      void (async () => {
        try {
          const captured = await captureFrameWithFallback(capture);
          if (!mountedRef.current || epochRef.current !== epoch || !enabledRef.current) {
            return;
          }
          if (!captured) {
            statsRef.current.failed += 1;
            console.warn('[useProactiveVoiceVision] 无可用画面帧，跳过发送');
            return;
          }
          if (!sendFn) {
            statsRef.current.failed += 1;
            console.warn('[useProactiveVoiceVision] sendDualStream 未注入，跳过发送');
            return;
          }
          const visionFrame: VisionFramePayload = {
            ...(utteranceSeq !== undefined ? { utteranceSeq } : {}),
            source: captured.source,
            image: captured.image,
            // 秒级 epoch 浮点，与服务端 time.time() 比较
            ts: Date.now() / 1000,
          };
          sendFn({ visionFrame });
          statsRef.current.sent += 1;
        } catch (err) {
          statsRef.current.failed += 1;
          console.warn('[useProactiveVoiceVision] 抓帧或发送失败:', err);
        }
      })();
    },
    [defaultCaptureFrame],
  );

  // 可选事件订阅：稳定 handler ref，避免上层传内联订阅函数时反复重订阅
  const handlerRef = useRef(handleDualStreamEvent);
  handlerRef.current = handleDualStreamEvent;
  useEffect(() => {
    if (!subscribeDualStreamEvents) return;
    const unsubscribe = subscribeDualStreamEvents((event) => handlerRef.current(event));
    return () => {
      if (typeof unsubscribe === 'function') unsubscribe();
    };
  }, [subscribeDualStreamEvents]);

  return { handleDualStreamEvent, stats: statsRef.current };
}

export default useProactiveVoiceVision;
