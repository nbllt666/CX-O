import { describe, expect, it, vi, beforeEach, afterEach } from 'vitest';
import { act, renderHook } from '@testing-library/react';

import { computeLipFrame, useLiveLipSync, vowelWeightsFor } from './useLiveLipSync';

// —— 可控 RAF + 可控时钟：逐帧手动推进（确定性，避免依赖真实帧时序） ——
const raf = vi.hoisted(() => {
  const pending = new Map<number, FrameRequestCallback>();
  let id = 0;
  return {
    pending,
    raf: ((cb: FrameRequestCallback) => {
      id += 1;
      pending.set(id, cb);
      return id;
    }) as (cb: FrameRequestCallback) => number,
    caf: ((n: number) => {
      pending.delete(n);
    }) as (n: number) => void,
    /** 推进一帧：取出当前挂起的回调执行一次 */
    frame(now: number) {
      const entries = [...pending.entries()];
      pending.clear();
      for (const [, cb] of entries) cb(now);
    },
  };
});
vi.stubGlobal('requestAnimationFrame', raf.raf as never);
vi.stubGlobal('cancelAnimationFrame', raf.caf as never);

describe('computeLipFrame 口型包络合成', () => {
  it('空文本 / 非正时长 / 超出时间线均归零', () => {
    expect(computeLipFrame('', 800, 100).volume).toBe(0);
    expect(computeLipFrame('你好', 0, 100).volume).toBe(0);
    expect(computeLipFrame('你好', 800, -1).volume).toBe(0);
    expect(computeLipFrame('你好', 800, 800).volume).toBe(0);
    expect(computeLipFrame('你好', 800, 800).vowels.a).toBe(0);
  });

  it('音节中部张口：音量 > 0 且元音权重归一', () => {
    // 4 字 / 800ms → 每字 200ms；100ms 处为第 1 字音节中点（半正弦峰值）
    const frame = computeLipFrame('你好世界', 800, 100);
    expect(frame.volume).toBeGreaterThan(0);
    expect(frame.volume).toBeLessThanOrEqual(1);
    const sum =
      frame.vowels.a + frame.vowels.i + frame.vowels.u + frame.vowels.e + frame.vowels.o;
    expect(sum).toBeCloseTo(1, 5);
  });

  it('标点/空白处闭口', () => {
    expect(computeLipFrame('，', 800, 100).volume).toBe(0);
    expect(computeLipFrame(' ', 800, 100).volume).toBe(0);
  });

  it('同一字元音权重确定性、不同字可给出不同主元音', () => {
    expect(vowelWeightsFor('你')).toEqual(vowelWeightsFor('你'));
    const set = new Set(['你', '好', '世', '界'].map((c) => JSON.stringify(vowelWeightsFor(c))));
    expect(set.size).toBeGreaterThan(1);
  });
});

describe('useLiveLipSync 播报时间线驱动口型', () => {
  let now = 0;
  let nowSpy: ReturnType<typeof vi.spyOn>;

  beforeEach(() => {
    now = 0;
    raf.pending.clear();
    nowSpy = vi.spyOn(performance, 'now').mockImplementation(() => now);
  });

  afterEach(() => {
    nowSpy.mockRestore();
    raf.pending.clear();
    vi.clearAllMocks();
  });

  it('无播报时口型归零', () => {
    const { result } = renderHook(() => useLiveLipSync());
    expect(result.current.volumeRef.current).toBe(0);
    expect(result.current.vowelWeightsRef.current).toEqual({ a: 0, i: 0, u: 0, e: 0, o: 0 });
    expect(raf.pending.size).toBe(0);
  });

  it('tts_sync 起播后逐帧写入口型，tts_end 归零并停 RAF', () => {
    const { result } = renderHook(() => useLiveLipSync());

    act(() => {
      result.current.onTTSSync({ playback_id: 'p1', server_ts: 0, text: '你好世界', duration: 800 });
    });
    expect(raf.pending.size).toBe(1);

    now = 100;
    act(() => {
      raf.frame(now);
    });
    expect(result.current.volumeRef.current).toBeGreaterThan(0);
    const vowels = result.current.vowelWeightsRef.current;
    expect(vowels.a + vowels.i + vowels.u + vowels.e + vowels.o).toBeGreaterThan(0);

    act(() => {
      result.current.onTTSEnd();
    });
    expect(result.current.volumeRef.current).toBe(0);
    expect(result.current.vowelWeightsRef.current).toEqual({ a: 0, i: 0, u: 0, e: 0, o: 0 });
    expect(raf.pending.size).toBe(0);
  });

  it('tts_tick 按服务端 position 重同步起点', () => {
    const { result } = renderHook(() => useLiveLipSync());

    act(() => {
      result.current.onTTSSync({ playback_id: 'p2', server_ts: 0, text: '你好世界', duration: 800 });
    });
    // 服务端已播 300ms（第 2 字音节中点），此时本地时钟仍为 0
    act(() => {
      result.current.onTTSTick({ playback_id: 'p2', server_ts: 0, position: 300 });
    });
    act(() => {
      raf.frame(now);
    });
    expect(result.current.volumeRef.current).toBeGreaterThan(0);
  });

  it('时间线走完自停并归零（不空转）', () => {
    const { result } = renderHook(() => useLiveLipSync());

    act(() => {
      result.current.onTTSSync({ playback_id: 'p3', server_ts: 0, text: '你好', duration: 200 });
    });
    now = 500;
    act(() => {
      raf.frame(now);
    });
    expect(result.current.volumeRef.current).toBe(0);
    expect(raf.pending.size).toBe(0);
  });

  it('断流复位（onDisconnect → reset）归零并停 RAF', () => {
    const { result } = renderHook(() => useLiveLipSync());

    act(() => {
      result.current.onTTSSync({ playback_id: 'p4', server_ts: 0, text: '你好世界', duration: 800 });
    });
    now = 100;
    act(() => {
      raf.frame(now);
    });
    act(() => {
      result.current.reset();
    });
    expect(result.current.volumeRef.current).toBe(0);
    expect(raf.pending.size).toBe(0);
  });

  it('卸载时取消 RAF（无泄漏）', () => {
    const { result, unmount } = renderHook(() => useLiveLipSync());
    act(() => {
      result.current.onTTSSync({ playback_id: 'p5', server_ts: 0, text: '你好世界', duration: 800 });
    });
    expect(raf.pending.size).toBe(1);
    unmount();
    expect(raf.pending.size).toBe(0);
  });
});
