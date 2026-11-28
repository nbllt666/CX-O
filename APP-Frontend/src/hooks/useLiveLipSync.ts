/**
 * useLiveLipSync — 直播场景口型数据源（OBS 形象源 / 直播分屏页）。
 *
 * 背景：`/ws/live` 无音频下行（后端 `live_client` 只广播 tts_sync / tts_tick / tts_end
 * 字幕播报时间线，不推音频帧；前端 useLiveWebSocket 对 ArrayBuffer 帧直接忽略），
 * 因此 OBS 浏览器源拿不到任何可分析音频，`AnalyserNode` 频谱路线不可用。
 * 本 hook 以服务端播报时间线为驱动源：每句播报给出 text + duration（+ tick position），
 * 据此按「1 字 ≈ 1 音节」合成音节级音量包络与五元音权重，写入 volumeRef /
 * vowelWeightsRef，供 PetAvatar → VRMViewer / Live2DViewer 渲染循环直读
 * （与 useTtsLipSync / useDanmakuVoice 同口径：RAF 直写 ref，不触发每帧重渲染）。
 *
 * 生命周期：
 * - tts_sync → 起播：记录起始时刻并启动 RAF；
 * - tts_tick → 用服务端 position 重同步起点（抵偿时钟漂移/丢帧）；
 * - tts_end / 断流（onDisconnect）/ 卸载 → 归零并 cancelAnimationFrame；
 * - 时间线走完（elapsed ≥ duration）→ 自停并归零，不空转。
 *
 * 刻意不建 AudioContext、不播任何声音：只产口型数据，因此不会与桌宠主窗的
 * TTSStreamPlayer / useDanmakuVoice 重复出声。
 */
import { useCallback, useEffect, useRef } from 'react';
import type { MutableRefObject } from 'react';

import type { VowelWeights } from './useAudioAnalyzer';
import type { TTSSyncData, TTSTickData } from './useLiveWebSocket';

/** 口型单帧（音量 0~1 + 五元音权重，与 useAudioAnalyzer 同口径） */
export interface LiveLipFrame {
  volume: number;
  vowels: VowelWeights;
}

export interface UseLiveLipSyncReturn {
  /** 口型音量（0~1），无播报时为 0 */
  volumeRef: MutableRefObject<number>;
  /** 口型元音权重，无播报时全零 */
  vowelWeightsRef: MutableRefObject<VowelWeights>;
  /** 播报开始（Live WS tts_sync）：起播并启动 RAF */
  onTTSSync: (data: TTSSyncData) => void;
  /** 播报进度（Live WS tts_tick）：按服务端 position 重同步起点 */
  onTTSTick: (data: TTSTickData) => void;
  /** 播报结束（Live WS tts_end）/ 断流复位：归零并停 RAF */
  onTTSEnd: () => void;
  /** 断流/卸载兜底复位（同 onTTSEnd） */
  reset: () => void;
}

const ZERO_VOWELS: VowelWeights = { a: 0, i: 0, u: 0, e: 0, o: 0 };
/** 元音键序（按字码取模挑主元音） */
const VOWEL_KEYS = ['a', 'i', 'u', 'e', 'o'] as const;
/** 逐帧平滑系数：抑制音节切换处的跳变（VRM 侧另有 lipSync 平滑，两级叠加保持自然） */
const SMOOTHING = 0.35;
/** 停顿字符（标点/空白）：闭口，避免标点处张口 */
const PAUSE_PATTERN = /[\s，。！？、,.!?；;：:…—~～\-（）()「」『』【】"'“”‘’]/;

/**
 * 单字主元音权重：按字码确定性取一个主元音（0.4/0.5/0.6）+ 其余均分，
 * 归一化和为 1；同一字每次结果一致（无随机抖动）。
 */
export function vowelWeightsFor(ch: string): VowelWeights {
  const code = ch.codePointAt(0) ?? 0;
  const dominant = VOWEL_KEYS[code % VOWEL_KEYS.length];
  const main = 0.4 + ((code >> 2) % 3) * 0.1;
  const rest = (1 - main) / 4;
  const weights: VowelWeights = { a: rest, i: rest, u: rest, e: rest, o: rest };
  weights[dominant] = main;
  return weights;
}

/**
 * 合成单帧口型：把「播报文本 + 总时长 + 已播时长」映射为音量包络与元音权重。
 *
 * 音节内包络取半正弦（起口 → 最大 → 闭合），每字叠加确定性响度差异；
 * 停顿字符返回全零（闭口）。超出时长/空文本返回全零。
 */
export function computeLipFrame(
  text: string,
  durationMs: number,
  elapsedMs: number,
): LiveLipFrame {
  const chars = Array.from(text || '');
  if (chars.length === 0 || !(durationMs > 0) || elapsedMs < 0 || elapsedMs >= durationMs) {
    return { volume: 0, vowels: { ...ZERO_VOWELS } };
  }
  const syllableMs = durationMs / chars.length;
  const index = Math.min(chars.length - 1, Math.floor(elapsedMs / syllableMs));
  const frac = Math.min(Math.max((elapsedMs - index * syllableMs) / syllableMs, 0), 1);
  const ch = chars[index];
  if (PAUSE_PATTERN.test(ch)) {
    return { volume: 0, vowels: { ...ZERO_VOWELS } };
  }
  const code = ch.codePointAt(0) ?? 0;
  const openness = Math.sin(Math.PI * frac) ** 0.7;
  const loudness = 0.6 + (code % 4) * 0.1; // 0.6 / 0.7 / 0.8 / 0.9
  return {
    volume: Math.min(1, openness * loudness),
    vowels: vowelWeightsFor(ch),
  };
}

interface AnnounceState {
  text: string;
  durationMs: number;
  /** 播报起点（performance.now() 基准） */
  startedAt: number;
}

export function useLiveLipSync(): UseLiveLipSyncReturn {
  const volumeRef = useRef(0);
  const vowelWeightsRef = useRef<VowelWeights>({ ...ZERO_VOWELS });
  const rafRef = useRef(0);
  const stateRef = useRef<AnnounceState | null>(null);

  const stop = useCallback(() => {
    stateRef.current = null;
    if (rafRef.current) {
      cancelAnimationFrame(rafRef.current);
      rafRef.current = 0;
    }
    volumeRef.current = 0;
    vowelWeightsRef.current = { ...ZERO_VOWELS };
  }, []);

  const tick = useCallback(() => {
    const state = stateRef.current;
    if (!state) {
      rafRef.current = 0;
      return;
    }
    const elapsed = performance.now() - state.startedAt;
    if (elapsed >= state.durationMs) {
      // 时间线走完：归零并自停（不空转），下一句由 tts_sync 重新起播
      stop();
      return;
    }
    const frame = computeLipFrame(state.text, state.durationMs, elapsed);
    volumeRef.current += (frame.volume - volumeRef.current) * SMOOTHING;
    const current = vowelWeightsRef.current;
    const target = frame.vowels;
    vowelWeightsRef.current = {
      a: current.a + (target.a - current.a) * SMOOTHING,
      i: current.i + (target.i - current.i) * SMOOTHING,
      u: current.u + (target.u - current.u) * SMOOTHING,
      e: current.e + (target.e - current.e) * SMOOTHING,
      o: current.o + (target.o - current.o) * SMOOTHING,
    };
    rafRef.current = requestAnimationFrame(tick);
  }, [stop]);

  const startLoop = useCallback(() => {
    if (rafRef.current) return;
    rafRef.current = requestAnimationFrame(tick);
  }, [tick]);

  const onTTSSync = useCallback(
    (data: TTSSyncData) => {
      const text = String(data?.text ?? '');
      const durationMs = Number(data?.duration);
      if (!text.trim() || !(durationMs > 0)) {
        stop();
        return;
      }
      stateRef.current = { text, durationMs, startedAt: performance.now() };
      startLoop();
    },
    [startLoop, stop],
  );

  const onTTSTick = useCallback(
    (data: TTSTickData) => {
      const state = stateRef.current;
      if (!state) return;
      const position = Number(data?.position);
      if (!Number.isFinite(position) || position < 0) return;
      // 服务端 position 为权威进度：重同步起点（保留最新 text/duration）
      state.startedAt = performance.now() - position;
      startLoop();
    },
    [startLoop],
  );

  // 卸载兜底：停 RAF 并清空状态（不触碰 ref 之外的 React state，无需重渲染）
  useEffect(() => {
    return () => {
      if (rafRef.current) {
        cancelAnimationFrame(rafRef.current);
      }
      rafRef.current = 0;
      stateRef.current = null;
    };
  }, []);

  return {
    volumeRef,
    vowelWeightsRef,
    onTTSSync,
    onTTSTick,
    onTTSEnd: stop,
    reset: stop,
  };
}

export default useLiveLipSync;
