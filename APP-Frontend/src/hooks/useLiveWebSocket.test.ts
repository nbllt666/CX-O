/**
 * useLiveWebSocket sessionId 守卫回归测试（第四轮体检 G 组 M3）。
 *
 * 场景：sessionIdRef 同步与守卫合并前，顶部 ref-sync effect 先行同步使守卫
 * 比较恒为 false（死分支），sessionId 变更永远不会触发重连。修复后变更必须
 * 经 transportReconnect 重建带新 session_id 的连接。WebSocket 以 Mock 注入。
 */
import { describe, it, expect, vi, afterEach } from 'vitest';
import { renderHook, act, cleanup } from '@testing-library/react';

import { useLiveWebSocket } from './useLiveWebSocket';

const READY_STATE = { CONNECTING: 0, OPEN: 1, CLOSING: 2, CLOSED: 3 } as const;

class MockWebSocket {
  static instances: MockWebSocket[] = [];
  static CONNECTING = READY_STATE.CONNECTING;
  static OPEN = READY_STATE.OPEN;
  static CLOSING = READY_STATE.CLOSING;
  static CLOSED = READY_STATE.CLOSED;

  url: string;
  readyState: number = READY_STATE.CONNECTING;
  onopen: ((ev: Event) => void) | null = null;
  onclose: ((ev: Event) => void) | null = null;
  onerror: ((ev: Event) => void) | null = null;
  onmessage: ((ev: MessageEvent) => void) | null = null;
  send = vi.fn();
  close = vi.fn();

  constructor(url: string) {
    this.url = url;
    MockWebSocket.instances.push(this);
  }

  /** 模拟连接建立成功 */
  open(): void {
    this.readyState = READY_STATE.OPEN;
    this.onopen?.(new Event('open'));
  }

  /** 模拟服务端关闭并派发 close 事件 */
  serverClose(code = 1006): void {
    this.readyState = READY_STATE.CLOSED;
    const ev = Object.assign(new Event('close'), { code, wasClean: false });
    this.onclose?.(ev as unknown as Event);
  }
}

function lastInstance(): MockWebSocket {
  return MockWebSocket.instances[MockWebSocket.instances.length - 1];
}

/** 消化 transportReconnect 内部 50ms 重连定时器 */
async function flushDelay(ms = 70): Promise<void> {
  await act(async () => {
    await new Promise((r) => setTimeout(r, ms));
  });
}

afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
  vi.clearAllMocks();
  MockWebSocket.instances.length = 0;
});

describe('useLiveWebSocket sessionId 变更重连（M3）', () => {
  it('sessionId 变更时重建连接且新 URL 携带新 session_id', async () => {
    vi.stubGlobal('WebSocket', MockWebSocket);

    const { rerender } = renderHook(
      ({ sid }: { sid?: string }) => useLiveWebSocket({ sessionId: sid }),
      { initialProps: { sid: undefined as string | undefined } },
    );
    await flushDelay();

    // 初始连接不带 session_id
    const first = lastInstance();
    expect(first.url).toContain('/ws/live');
    expect(first.url).not.toContain('session_id');

    // sessionId 变更 → 守卫放行 → 断开 + 延迟重建
    rerender({ sid: 'room-1' });
    await flushDelay();

    const second = lastInstance();
    expect(second).not.toBe(first);
    expect(second.url).toContain('session_id=room-1');
  });

  it('sessionId 未变化时不触发重连', async () => {
    vi.stubGlobal('WebSocket', MockWebSocket);

    const { rerender } = renderHook(
      ({ sid }: { sid?: string }) => useLiveWebSocket({ sessionId: sid }),
      { initialProps: { sid: 'room-keep' as string | undefined } },
    );
    await flushDelay();
    const count = MockWebSocket.instances.length;

    // 相同值 rerender（如父组件无关状态更新导致）：守卫相等不动作
    rerender({ sid: 'room-keep' });
    await flushDelay();

    expect(MockWebSocket.instances.length).toBe(count);
  });
});

describe('useLiveWebSocket interrupt 消息路由（D5）', () => {
  it('收到 type=interrupt 时触发 onInterrupt 并透传 data', async () => {
    vi.stubGlobal('WebSocket', MockWebSocket);

    const onInterrupt = vi.fn();
    renderHook(() => useLiveWebSocket({ onInterrupt }));
    await flushDelay();

    // 建连 + 打开
    const ws = lastInstance();
    await act(async () => {
      ws.onopen?.(new Event('open'));
    });

    // 模拟后端 ASR 打断判定命中推送（live_client.py: {"type":"interrupt","data":{...}}）
    await act(async () => {
      ws.onmessage?.(
        new MessageEvent('message', {
          data: JSON.stringify({
            type: 'interrupt',
            data: { source: 'asr', text: '停一下', decision: 'barge_in' },
          }),
        }),
      );
    });

    expect(onInterrupt).toHaveBeenCalledTimes(1);
    expect(onInterrupt).toHaveBeenCalledWith({
      source: 'asr',
      text: '停一下',
      decision: 'barge_in',
    });
  });

  it('interrupt 消息缺 data 时不触发回调（与 tts_end 同口径防误触）', async () => {
    vi.stubGlobal('WebSocket', MockWebSocket);

    const onInterrupt = vi.fn();
    renderHook(() => useLiveWebSocket({ onInterrupt }));
    await flushDelay();

    const ws = lastInstance();
    await act(async () => {
      ws.onopen?.(new Event('open'));
    });
    await act(async () => {
      ws.onmessage?.(new MessageEvent('message', { data: JSON.stringify({ type: 'interrupt' }) }));
    });

    expect(onInterrupt).not.toHaveBeenCalled();
  });
});

describe('useLiveWebSocket 流式消息路由（分片/终稿语义）', () => {
  it('stream 以 final=false 回调，response 以 final=true 回调（后端 stream 只推增量分片）', async () => {
    vi.stubGlobal('WebSocket', MockWebSocket);

    const onStreamContent = vi.fn();
    renderHook(() => useLiveWebSocket({ onStreamContent }));
    await flushDelay();

    const ws = lastInstance();
    await act(async () => {
      ws.onopen?.(new Event('open'));
    });

    await act(async () => {
      ws.onmessage?.(
        new MessageEvent('message', { data: JSON.stringify({ type: 'stream', data: { content: '你' } }) }),
      );
      ws.onmessage?.(
        new MessageEvent('message', { data: JSON.stringify({ type: 'stream', data: { content: '好' } }) }),
      );
      ws.onmessage?.(
        new MessageEvent('message', {
          data: JSON.stringify({ type: 'response', data: { content: '你好' } }),
        }),
      );
    });

    expect(onStreamContent.mock.calls).toEqual([
      ['你', { final: false }],
      ['好', { final: false }],
      ['你好', { final: true }],
    ]);
  });
});

describe('useLiveWebSocket 重连退避（与 /ws 同口径）', () => {
  it('断线后首次重连为 1s 退避，8 次后停止自动重连并暴露 reconnectExhausted', () => {
    vi.useFakeTimers();
    // 抖动项 = 0（±30% * 0），使延迟可精确断言
    vi.spyOn(Math, 'random').mockReturnValue(0.5);
    vi.stubGlobal('WebSocket', MockWebSocket);

    const { result } = renderHook(() => useLiveWebSocket({ sessionId: 'room-backoff' }));
    expect(MockWebSocket.instances.length).toBe(1);
    act(() => lastInstance().open());
    act(() => lastInstance().serverClose(1006));

    // 旧实现首包 100ms / 定频阶梯；新策略 baseDelay=1000ms
    act(() => {
      vi.advanceTimersByTime(999);
    });
    expect(MockWebSocket.instances.length).toBe(1);
    act(() => {
      vi.advanceTimersByTime(1);
    });
    expect(MockWebSocket.instances.length).toBe(2);

    // 跑满退避阶梯：8 次自动重连后停止
    for (let i = 0; i < 8; i++) {
      act(() => {
        lastInstance().serverClose(1006);
      });
      act(() => {
        vi.advanceTimersByTime(31000);
      });
    }
    expect(MockWebSocket.instances.length).toBe(9);
    expect(result.current.reconnectExhausted).toBe(true);
    expect(result.current.isConnected).toBe(false);

    act(() => {
      vi.advanceTimersByTime(60000);
    });
    expect(MockWebSocket.instances.length).toBe(9);
  });
});
