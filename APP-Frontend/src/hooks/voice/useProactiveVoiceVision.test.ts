/**
 * useProactiveVoiceVision 单测（Task 6.3）。
 *
 * 覆盖：speech_start 触发屏幕抓帧并发送（utterance_seq 回填）/ screen 失败回落 camera /
 * 两者均失败仅告警不发送 / 去抖窗口 800ms / 同 utterance_seq 只发 1 帧 /
 * 缺失 utterance_seq 时省略字段 / enabled=false 不抓不发 / 抓帧抛异常仅告警 /
 * 卸载取消在途回写 / 订阅器注入与取消。
 */
import { act, cleanup, renderHook } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';

import {
  PROACTIVE_CAPTURE_GUARD_MS,
  PROACTIVE_PREFER_SOURCE,
  useProactiveVoiceVision,
} from './useProactiveVoiceVision';
import type { DualStreamEventLike } from './useProactiveVoiceVision';

/** 冲刷异步抓帧 + 发送链的微任务（多轮 Promise.resolve 保证各层 await 完成） */
async function flushMicrotasks(): Promise<void> {
  for (let i = 0; i < 12; i += 1) {
    await Promise.resolve();
  }
}

function speechStart(utteranceSeq?: number): DualStreamEventLike {
  return {
    type: 'vad_status',
    data: {
      status: 'speech_start',
      ...(utteranceSeq !== undefined ? { utterance_seq: utteranceSeq } : {}),
    },
  };
}

afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.restoreAllMocks();
  vi.clearAllMocks();
});

describe('useProactiveVoiceVision 触发与发送', () => {
  it('speech_start 触发屏幕抓帧并发送 visionFrame（utterance_seq 回填，ts 秒级）', async () => {
    vi.useFakeTimers();
    vi.setSystemTime(new Date('2026-01-01T00:00:00.000Z'));
    const captureFrame = vi.fn(async (source: 'screen' | 'camera') =>
      `data:image/jpeg;base64,${source}`,
    );
    const sendDualStream = vi.fn();

    const { result } = renderHook(() =>
      useProactiveVoiceVision({ enabled: true, sendDualStream, captureFrame }),
    );

    await act(async () => {
      result.current.handleDualStreamEvent(speechStart(3));
      await flushMicrotasks();
    });

    expect(PROACTIVE_PREFER_SOURCE).toBe('screen');
    expect(captureFrame).toHaveBeenCalledTimes(1);
    expect(captureFrame).toHaveBeenCalledWith('screen');
    expect(sendDualStream).toHaveBeenCalledTimes(1);
    const payload = sendDualStream.mock.calls[0]?.[0];
    expect(payload).toEqual({
      visionFrame: {
        utteranceSeq: 3,
        source: 'screen',
        image: 'data:image/jpeg;base64,screen',
        ts: Date.now() / 1000,
      },
    });
    expect(result.current.stats.sent).toBe(1);
  });

  it('缺失 utterance_seq 时 visionFrame 省略该字段；每次 speech_start 成一帧', async () => {
    vi.useFakeTimers();
    vi.setSystemTime(new Date('2026-01-01T00:00:00.000Z'));
    const captureFrame = vi.fn(async () => 'data:image/jpeg;base64,frame');
    const sendDualStream = vi.fn();

    const { result } = renderHook(() =>
      useProactiveVoiceVision({ enabled: true, sendDualStream, captureFrame }),
    );

    await act(async () => {
      result.current.handleDualStreamEvent(speechStart());
      await flushMicrotasks();
    });
    expect(sendDualStream).toHaveBeenCalledTimes(1);
    const payload = sendDualStream.mock.calls[0]?.[0];
    expect(payload?.visionFrame).toBeDefined();
    expect('utteranceSeq' in (payload?.visionFrame ?? {})).toBe(false);
    expect(JSON.stringify(payload?.visionFrame ?? {})).not.toContain('utteranceSeq');

    // 窗口外第二次 speech_start（仍无 seq）→ 另成一帧
    act(() => {
      vi.advanceTimersByTime(PROACTIVE_CAPTURE_GUARD_MS);
    });
    await act(async () => {
      result.current.handleDualStreamEvent(speechStart());
      await flushMicrotasks();
    });
    expect(captureFrame).toHaveBeenCalledTimes(2);
    expect(sendDualStream).toHaveBeenCalledTimes(2);
  });
});

describe('useProactiveVoiceVision 抓帧回落与失败降级', () => {
  it('screen 返回 null 时回落 camera 并发送 camera 帧', async () => {
    const captureFrame = vi.fn(async (source: 'screen' | 'camera') =>
      source === 'camera' ? 'data:image/jpeg;base64,camera' : null,
    );
    const sendDualStream = vi.fn();
    const warn = vi.spyOn(console, 'warn').mockImplementation(() => {});

    const { result } = renderHook(() =>
      useProactiveVoiceVision({ enabled: true, sendDualStream, captureFrame }),
    );

    await act(async () => {
      result.current.handleDualStreamEvent(speechStart(9));
      await flushMicrotasks();
    });

    expect(captureFrame.mock.calls.map((c) => c[0])).toEqual(['screen', 'camera']);
    expect(sendDualStream).toHaveBeenCalledTimes(1);
    expect(sendDualStream.mock.calls[0]?.[0].visionFrame).toMatchObject({
      utteranceSeq: 9,
      source: 'camera',
      image: 'data:image/jpeg;base64,camera',
    });
    expect(warn).not.toHaveBeenCalled();
  });

  it('screen 抛异常时回落 camera 并成功发送', async () => {
    const captureFrame = vi.fn(async (source: 'screen' | 'camera') => {
      if (source === 'screen') throw new Error('screen denied');
      return 'data:image/jpeg;base64,camera';
    });
    const sendDualStream = vi.fn();
    const warn = vi.spyOn(console, 'warn').mockImplementation(() => {});

    const { result } = renderHook(() =>
      useProactiveVoiceVision({ enabled: true, sendDualStream, captureFrame }),
    );

    await act(async () => {
      result.current.handleDualStreamEvent(speechStart(10));
      await flushMicrotasks();
    });

    expect(sendDualStream).toHaveBeenCalledTimes(1);
    expect(sendDualStream.mock.calls[0]?.[0].visionFrame).toMatchObject({
      utteranceSeq: 10,
      source: 'camera',
      image: 'data:image/jpeg;base64,camera',
    });
    expect(warn).toHaveBeenCalled();
  });

  it('screen 与 camera 均无帧 → 不发送且 console.warn', async () => {
    const captureFrame = vi.fn(async () => null);
    const sendDualStream = vi.fn();
    const warn = vi.spyOn(console, 'warn').mockImplementation(() => {});

    const { result } = renderHook(() =>
      useProactiveVoiceVision({ enabled: true, sendDualStream, captureFrame }),
    );

    await act(async () => {
      result.current.handleDualStreamEvent(speechStart(11));
      await flushMicrotasks();
    });

    expect(captureFrame).toHaveBeenCalledTimes(2);
    expect(sendDualStream).not.toHaveBeenCalled();
    expect(warn).toHaveBeenCalled();
    expect(result.current.stats.failed).toBe(1);
  });

  it('抓帧抛异常 → 仅告警不抛异常', async () => {
    const captureFrame = vi.fn(async () => {
      throw new Error('capture boom');
    });
    const sendDualStream = vi.fn();
    const warn = vi.spyOn(console, 'warn').mockImplementation(() => {});

    const { result } = renderHook(() =>
      useProactiveVoiceVision({ enabled: true, sendDualStream, captureFrame }),
    );

    await act(async () => {
      result.current.handleDualStreamEvent(speechStart(12));
      await flushMicrotasks();
    });

    expect(sendDualStream).not.toHaveBeenCalled();
    expect(warn).toHaveBeenCalled();
    expect(result.current.stats.failed).toBe(1);
  });
});

describe('useProactiveVoiceVision 去抖与门控', () => {
  it('800ms 去抖窗口内忽略第二次 speech_start，窗口外放行', async () => {
    vi.useFakeTimers();
    vi.setSystemTime(new Date('2026-01-01T00:00:00.000Z'));
    const captureFrame = vi.fn(async () => 'data:image/jpeg;base64,frame');
    const sendDualStream = vi.fn();

    const { result } = renderHook(() =>
      useProactiveVoiceVision({ enabled: true, sendDualStream, captureFrame }),
    );

    await act(async () => {
      result.current.handleDualStreamEvent(speechStart(1));
      await flushMicrotasks();
    });
    expect(captureFrame).toHaveBeenCalledTimes(1);
    expect(sendDualStream).toHaveBeenCalledTimes(1);

    // 窗口内（799ms）：不抓不发
    act(() => {
      vi.advanceTimersByTime(PROACTIVE_CAPTURE_GUARD_MS - 1);
    });
    await act(async () => {
      result.current.handleDualStreamEvent(speechStart(2));
      await flushMicrotasks();
    });
    expect(captureFrame).toHaveBeenCalledTimes(1);
    expect(sendDualStream).toHaveBeenCalledTimes(1);
    expect(result.current.stats.skipped).toBe(1);

    // 达到 800ms：放行
    act(() => {
      vi.advanceTimersByTime(1);
    });
    await act(async () => {
      result.current.handleDualStreamEvent(speechStart(3));
      await flushMicrotasks();
    });
    expect(captureFrame).toHaveBeenCalledTimes(2);
    expect(sendDualStream).toHaveBeenCalledTimes(2);
  });

  it('同一 utterance_seq 只发 1 帧（窗口外仍忽略重复 seq）', async () => {
    vi.useFakeTimers();
    vi.setSystemTime(new Date('2026-01-01T00:00:00.000Z'));
    const captureFrame = vi.fn(async () => 'data:image/jpeg;base64,frame');
    const sendDualStream = vi.fn();

    const { result } = renderHook(() =>
      useProactiveVoiceVision({ enabled: true, sendDualStream, captureFrame }),
    );

    await act(async () => {
      result.current.handleDualStreamEvent(speechStart(5));
      await flushMicrotasks();
    });
    expect(sendDualStream).toHaveBeenCalledTimes(1);

    act(() => {
      vi.advanceTimersByTime(PROACTIVE_CAPTURE_GUARD_MS);
    });
    await act(async () => {
      result.current.handleDualStreamEvent(speechStart(5));
      await flushMicrotasks();
    });
    expect(captureFrame).toHaveBeenCalledTimes(1);
    expect(sendDualStream).toHaveBeenCalledTimes(1);

    act(() => {
      vi.advanceTimersByTime(PROACTIVE_CAPTURE_GUARD_MS);
    });
    await act(async () => {
      result.current.handleDualStreamEvent(speechStart(6));
      await flushMicrotasks();
    });
    expect(captureFrame).toHaveBeenCalledTimes(2);
    expect(sendDualStream).toHaveBeenCalledTimes(2);
  });

  it('enabled=false 时收到 speech_start 不抓帧不发送', async () => {
    const captureFrame = vi.fn(async () => 'data:image/jpeg;base64,frame');
    const sendDualStream = vi.fn();

    const { result } = renderHook(() =>
      useProactiveVoiceVision({ enabled: false, sendDualStream, captureFrame }),
    );

    await act(async () => {
      result.current.handleDualStreamEvent(speechStart(8));
      await flushMicrotasks();
    });

    expect(captureFrame).not.toHaveBeenCalled();
    expect(sendDualStream).not.toHaveBeenCalled();
    expect(result.current.stats.skipped).toBe(1);
  });

  it('非 speech_start / 非 vad_status 事件不触发抓帧', async () => {
    const captureFrame = vi.fn(async () => 'data:image/jpeg;base64,frame');
    const sendDualStream = vi.fn();

    const { result } = renderHook(() =>
      useProactiveVoiceVision({ enabled: true, sendDualStream, captureFrame }),
    );

    await act(async () => {
      result.current.handleDualStreamEvent({ type: 'vad_status', data: { status: 'speech_end' } });
      result.current.handleDualStreamEvent({ type: 'voice.partial', data: { text: 'hi' } });
      await flushMicrotasks();
    });

    expect(captureFrame).not.toHaveBeenCalled();
    expect(sendDualStream).not.toHaveBeenCalled();
  });
});

describe('useProactiveVoiceVision 事件订阅与清理', () => {
  it('注入 subscribeDualStreamEvents 时经订阅器接收事件，卸载时取消订阅', async () => {
    let listener: (event: DualStreamEventLike) => void = () => {};
    const unsubscribe = vi.fn();
    const subscribeDualStreamEvents = vi.fn((cb: (event: DualStreamEventLike) => void) => {
      listener = cb;
      return unsubscribe;
    });
    const captureFrame = vi.fn(async () => 'data:image/jpeg;base64,frame');
    const sendDualStream = vi.fn();

    const { unmount } = renderHook(() =>
      useProactiveVoiceVision({
        enabled: true,
        sendDualStream,
        captureFrame,
        subscribeDualStreamEvents,
      }),
    );

    expect(subscribeDualStreamEvents).toHaveBeenCalledTimes(1);
    await act(async () => {
      listener(speechStart(2));
      await flushMicrotasks();
    });
    expect(sendDualStream).toHaveBeenCalledTimes(1);
    expect(sendDualStream.mock.calls[0]?.[0].visionFrame?.utteranceSeq).toBe(2);

    unmount();
    expect(unsubscribe).toHaveBeenCalledTimes(1);
  });

  it('卸载后取消未完成抓帧的回写（不发送）', async () => {
    let resolveCapture: (v: string | null) => void = () => {};
    const captureFrame = vi.fn(
      () =>
        new Promise<string | null>((resolve) => {
          resolveCapture = resolve;
        }),
    );
    const sendDualStream = vi.fn();

    const { result, unmount } = renderHook(() =>
      useProactiveVoiceVision({ enabled: true, sendDualStream, captureFrame }),
    );

    act(() => {
      result.current.handleDualStreamEvent(speechStart(4));
    });
    expect(captureFrame).toHaveBeenCalledWith('screen');

    unmount();
    await act(async () => {
      resolveCapture('data:image/jpeg;base64,late');
      await flushMicrotasks();
    });

    expect(sendDualStream).not.toHaveBeenCalled();
  });
});
