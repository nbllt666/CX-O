/**
 * useWSTransport 传输层单测（第四轮体检 G 组 L6 + M2 底座）。
 *
 * Mock WebSocket 模拟 readyState 流转，覆盖：
 * - L6a：connect 守卫对 CLOSING 半关闭态的拦截（防新旧 socket 并存）
 * - L6b：迟到旧 socket onclose 的身份校验（不污染新连接状态/不重复回调与重连调度）
 * - M2 底座：服务端干净关闭（code=1000）仅经 close 事件触发 caller onClose
 */
import { describe, it, expect, vi, afterEach } from 'vitest';
import { renderHook, act, cleanup } from '@testing-library/react';

import { useWSTransport, computeBackoffDelay, DEFAULT_BACKOFF } from './transport';

const READY_STATE = { CONNECTING: 0, OPEN: 1, CLOSING: 2, CLOSED: 3 } as const;

class MockWebSocket {
  static instances: MockWebSocket[] = [];
  static CONNECTING = READY_STATE.CONNECTING;
  static OPEN = READY_STATE.OPEN;
  static CLOSING = READY_STATE.CLOSING;
  static CLOSED = READY_STATE.CLOSED;

  url: string;
  binaryType: string | undefined;
  readyState: number = READY_STATE.CONNECTING;
  onopen: ((ev: Event) => void) | null = null;
  onclose: ((ev: Event) => void) | null = null;
  onerror: ((ev: Event) => void) | null = null;
  onmessage: ((ev: MessageEvent) => void) | null = null;
  send = vi.fn();
  close = vi.fn(() => {
    if (this.readyState === READY_STATE.CLOSED || this.readyState === READY_STATE.CLOSING) return;
    // 真实浏览器：readyState 先变 CLOSED，close 事件在后续任务派发——本 mock 不自动派发，
    // 由用例显式调用 serverClose()/lateClose() 控制事件时序
    this.readyState = READY_STATE.CLOSED;
  });

  constructor(url: string) {
    this.url = url;
    MockWebSocket.instances.push(this);
  }

  /** 模拟连接建立成功 */
  open(): void {
    this.readyState = READY_STATE.OPEN;
    this.onopen?.(new Event('open'));
  }

  /** 模拟服务端关闭并派发 close 事件（可选携带 code，如 1000 干净关闭） */
  serverClose(code = 1000): void {
    this.readyState = READY_STATE.CLOSED;
    const ev = Object.assign(new Event('close'), { code, wasClean: true });
    this.onclose?.(ev as unknown as Event);
  }
}

function lastInstance(): MockWebSocket {
  return MockWebSocket.instances[MockWebSocket.instances.length - 1];
}

afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.unstubAllGlobals();
  vi.clearAllMocks();
  // 静态实例数组跨用例累积会让「连接次数」断言失真，逐用例清空
  MockWebSocket.instances.length = 0;
});

describe('useWSTransport connect 守卫与 onclose 身份校验（L6）', () => {
  it('L6a: socket 处于 CLOSING 半关闭态时 connect 不新建', async () => {
    vi.stubGlobal('WebSocket', MockWebSocket);
    const { result } = renderHook(() =>
      useWSTransport({ urlBuilder: () => 'ws://test/ws', reconnect: { strategy: 'none' } }),
    );
    await act(async () => {});

    const first = lastInstance();
    first.open();
    // 半关闭态（close 已发起但尚未彻底关闭）
    first.readyState = READY_STATE.CLOSING;
    const before = MockWebSocket.instances.length;
    result.current.connect();

    expect(MockWebSocket.instances.length).toBe(before);
    expect(lastInstance().readyState).toBe(READY_STATE.CLOSING);
  });

  it('L6b: 迟到的旧 socket onclose 不污染新连接、不重复触发 onClose 与重连调度', async () => {
    vi.stubGlobal('WebSocket', MockWebSocket);
    const onClose = vi.fn();
    const { result } = renderHook(() =>
      useWSTransport({
        urlBuilder: () => 'ws://test/ws',
        reconnect: { strategy: 'fixed', delay: 30 },
        onClose,
      }),
    );
    await act(async () => {});

    const old = lastInstance();
    await act(async () => {
      old.open();
    });
    expect(result.current.isConnected).toBe(true);

    // 模拟「readyState 已 CLOSED 但 close 事件未派发」的真实窗口内新建后继连接：
    old.close(); // readyState → CLOSED（不派发事件）
    result.current.connect(); // 守卫见 CLOSED 放行 → 新建
    const fresh = lastInstance();
    expect(fresh).not.toBe(old);
    await act(async () => {
      fresh.open();
    });

    // 迟到的旧 socket close 事件此刻到达
    old.serverClose(1006);

    // 身份校验拦截：新连接状态不被污染、onClose 不被重复触发、无叠加重连定时器效果
    expect(result.current.isConnected).toBe(true);
    expect(onClose).not.toHaveBeenCalled();

    // 新连接自身正常关闭时，闭环仍然工作
    await act(async () => {
      fresh.serverClose(1000);
    });
    expect(onClose).toHaveBeenCalledTimes(1);
    expect(result.current.isConnected).toBe(false);
  });
});

describe('useWSTransport 服务端干净关闭回调语义（M2 底座）', () => {
  it('M2: 服务端干净关闭(code=1000) 仅经 close 事件触发 caller onClose 并按策略重连', async () => {
    vi.stubGlobal('WebSocket', MockWebSocket);
    const onError = vi.fn();
    const onClose = vi.fn();
    const { result } = renderHook(() =>
      useWSTransport({
        urlBuilder: () => 'ws://test/ws',
        reconnect: { strategy: 'fixed', delay: 25 },
        onClose,
        onError,
      }),
    );
    await act(async () => {});

    const ws = lastInstance();
    await act(async () => {
      ws.open();
    });
    expect(result.current.isConnected).toBe(true);

    // 服务端干净关闭：不应走 error 分支
    await act(async () => {
      ws.serverClose(1000);
    });
    expect(onClose).toHaveBeenCalledTimes(1);
    expect(onError).not.toHaveBeenCalled();
    expect(result.current.isConnected).toBe(false);

    // fixed 重连按 delay 到期后建立新连接
    await act(async () => {
      await new Promise((r) => setTimeout(r, 40));
    });
    expect(MockWebSocket.instances.length).toBeGreaterThanOrEqual(2);
    expect(lastInstance()).not.toBe(ws);
  });
});

/** random 固定 0.5 → 抖动项恒为 0，延迟等于理论值，便于精确断言阶梯 */
const NO_JITTER = () => 0.5;

/** 推进到下一次重连并断言「恰好 delay ms 才新建连接」 */
function expectReconnectAfter(delay: number): void {
  const before = MockWebSocket.instances.length;
  act(() => {
    vi.advanceTimersByTime(delay - 1);
  });
  expect(MockWebSocket.instances.length).toBe(before);
  act(() => {
    vi.advanceTimersByTime(1);
  });
  expect(MockWebSocket.instances.length).toBe(before + 1);
}

/**
 * 反复「关闭当前连接 + 推进超长时间」驱动退避阶梯跑满。
 * attempts 次断线后连接数应为 attempts（每轮新建一条）+ 1（初始连接）。
 */
function driveReconnectAttempts(times: number): void {
  for (let i = 0; i < times; i++) {
    act(() => {
      lastInstance().serverClose(1006);
    });
    // 覆盖抖动后仍封顶的 maxDelay
    act(() => {
      vi.advanceTimersByTime(DEFAULT_BACKOFF.maxDelay + 1000);
    });
  }
}

describe('computeBackoffDelay 指数退避 + 抖动 + 上限', () => {
  it('抖动为 0 时延迟按 1s/2s/4s/8s/16s 增长，超过上限后恒为 30s', () => {
    const params = { strategy: 'backoff' as const, random: NO_JITTER };
    expect([0, 1, 2, 3, 4, 5, 6, 7].map((n) => computeBackoffDelay(params, n))).toEqual([
      1000, 2000, 4000, 8000, 16000, 30000, 30000, 30000,
    ]);
  });

  it('抖动区间为 ±30%，且抖动后仍以 maxDelay 封顶', () => {
    const low = { strategy: 'backoff' as const, random: () => 0 };
    const high = { strategy: 'backoff' as const, random: () => 1 };
    expect(computeBackoffDelay(low, 0)).toBe(700);
    expect(computeBackoffDelay(high, 0)).toBe(1300);
    expect(computeBackoffDelay(low, 1)).toBe(1400);
    expect(computeBackoffDelay(high, 1)).toBe(2600);

    // 上限不被 +30% 抖动放大（30s * 1.3 = 39s 必须被压回 30s）
    for (let n = 0; n < 12; n++) {
      expect(computeBackoffDelay(high, n)).toBeLessThanOrEqual(DEFAULT_BACKOFF.maxDelay);
      expect(computeBackoffDelay(low, n)).toBeLessThanOrEqual(DEFAULT_BACKOFF.maxDelay);
      expect(computeBackoffDelay(low, n)).toBeGreaterThanOrEqual(0);
    }
  });

  it('参数可覆盖：baseDelay / factor / maxDelay / jitterRatio', () => {
    const params = {
      strategy: 'backoff' as const,
      baseDelay: 100,
      factor: 3,
      maxDelay: 1000,
      jitterRatio: 0,
    };
    expect([0, 1, 2, 3].map((n) => computeBackoffDelay(params, n))).toEqual([100, 300, 900, 1000]);
  });
});

describe('useWSTransport 指数退避重连（backoff）', () => {
  it('第 1/2/3 次重连延迟递增且每次都要等满延迟才建连', () => {
    vi.useFakeTimers();
    vi.stubGlobal('WebSocket', MockWebSocket);
    renderHook(() =>
      useWSTransport({
        urlBuilder: () => 'ws://test/backoff',
        reconnect: { strategy: 'backoff', random: NO_JITTER },
      }),
    );
    expect(MockWebSocket.instances.length).toBe(1);

    act(() => {
      lastInstance().serverClose(1006);
    });
    expectReconnectAfter(1000);
    act(() => {
      lastInstance().serverClose(1006);
    });
    expectReconnectAfter(2000);
    act(() => {
      lastInstance().serverClose(1006);
    });
    expectReconnectAfter(4000);
  });

  it('连续失败达到上限（8 次）后停止自动重连，并暴露 reconnectExhausted + 经 onError 通知', () => {
    vi.useFakeTimers();
    vi.stubGlobal('WebSocket', MockWebSocket);
    const onError = vi.fn();
    const { result } = renderHook(() =>
      useWSTransport({
        urlBuilder: () => 'ws://test/backoff',
        reconnect: { strategy: 'backoff', random: NO_JITTER },
        onError,
      }),
    );

    // 前 8 次断线各调度一次重连
    driveReconnectAttempts(DEFAULT_BACKOFF.maxAttempts);
    expect(MockWebSocket.instances.length).toBe(DEFAULT_BACKOFF.maxAttempts + 1);
    expect(result.current.reconnectExhausted).toBe(false);

    // 第 9 次断线：计数已到上限 → 不再调度重连
    act(() => {
      lastInstance().serverClose(1006);
    });
    act(() => {
      vi.advanceTimersByTime(DEFAULT_BACKOFF.maxDelay * 3);
    });
    expect(MockWebSocket.instances.length).toBe(DEFAULT_BACKOFF.maxAttempts + 1);
    expect(result.current.reconnectExhausted).toBe(true);
    expect(result.current.isConnected).toBe(false);
    expect(onError).toHaveBeenCalledTimes(1);
    expect(onError).toHaveBeenCalledWith(expect.stringContaining('auto-reconnect stopped'));
  });

  it('连接成功后计数重置：再次断线仍从 baseDelay 起算', () => {
    vi.useFakeTimers();
    vi.stubGlobal('WebSocket', MockWebSocket);
    renderHook(() =>
      useWSTransport({
        urlBuilder: () => 'ws://test/backoff',
        reconnect: { strategy: 'backoff', random: NO_JITTER },
      }),
    );

    // 第 1 次断线 → 1s 后重连，并让新连接建立成功（计数复位）
    act(() => {
      lastInstance().serverClose(1006);
    });
    expectReconnectAfter(1000);
    act(() => {
      lastInstance().open();
    });

    // 再次断线：延迟仍是 1s（若未复位会变成 2s）
    act(() => {
      lastInstance().serverClose(1006);
    });
    expectReconnectAfter(1000);
  });

  it('耗尽后页面恢复可见（visibilitychange）立即重试一次并复位状态', () => {
    vi.useFakeTimers();
    vi.stubGlobal('WebSocket', MockWebSocket);
    const { result } = renderHook(() =>
      useWSTransport({
        urlBuilder: () => 'ws://test/backoff',
        reconnect: { strategy: 'backoff', random: NO_JITTER },
      }),
    );

    driveReconnectAttempts(DEFAULT_BACKOFF.maxAttempts);
    act(() => {
      lastInstance().serverClose(1006);
    });
    expect(result.current.reconnectExhausted).toBe(true);
    const exhaustedCount = MockWebSocket.instances.length;

    expect(document.visibilityState).toBe('visible');
    act(() => {
      document.dispatchEvent(new Event('visibilitychange'));
    });

    expect(MockWebSocket.instances.length).toBe(exhaustedCount + 1);
    expect(result.current.reconnectExhausted).toBe(false);
  });

  it('耗尽后网络恢复（online）立即重试一次，且重试后重新走完整退避阶梯', () => {
    vi.useFakeTimers();
    vi.stubGlobal('WebSocket', MockWebSocket);
    const { result } = renderHook(() =>
      useWSTransport({
        urlBuilder: () => 'ws://test/backoff',
        reconnect: { strategy: 'backoff', random: NO_JITTER },
      }),
    );

    driveReconnectAttempts(DEFAULT_BACKOFF.maxAttempts);
    act(() => {
      lastInstance().serverClose(1006);
    });
    expect(result.current.reconnectExhausted).toBe(true);
    const exhaustedCount = MockWebSocket.instances.length;

    act(() => {
      window.dispatchEvent(new Event('online'));
    });
    expect(MockWebSocket.instances.length).toBe(exhaustedCount + 1);

    // 计数已归零 → 下一次断线重连延迟回到 baseDelay
    act(() => {
      lastInstance().serverClose(1006);
    });
    expectReconnectAfter(1000);
  });

  it('exhausted 状态下若已存在排定重连定时器则不重复建连', () => {
    vi.useFakeTimers();
    vi.stubGlobal('WebSocket', MockWebSocket);
    renderHook(() =>
      useWSTransport({
        urlBuilder: () => 'ws://test/backoff',
        reconnect: { strategy: 'backoff', random: NO_JITTER },
      }),
    );

    // 尚未耗尽：断线后有排定定时器，此时 online 事件不应额外建连
    act(() => {
      lastInstance().serverClose(1006);
    });
    const before = MockWebSocket.instances.length;
    act(() => {
      window.dispatchEvent(new Event('online'));
    });
    expect(MockWebSocket.instances.length).toBe(before);
  });
});
