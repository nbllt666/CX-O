/**
 * useWebSocket 服务端干净关闭回调集成测试（第四轮体检 G 组 M2）。
 *
 * 场景：服务端干净关闭（close code=1000）只派发 close 事件、不派发 error 事件——
 * caller 的 onDisconnect 必须被调用（PetPage 依赖它复位 isLoading / asrMsgIdRef，
 * 否则页面加载态永久卡死）。WebSocket 全局以 Mock 替身注入。
 *
 * 另含 D6/D9 新增路由用例：voice.speaker 回调、cluster_event toast、事件存档。
 */
import { describe, it, expect, vi, afterEach, beforeEach } from 'vitest';
import { renderHook, act, cleanup } from '@testing-library/react';

import { useWebSocket, type DualStreamPayload } from './useWebSocket';
import { useToastStore } from '../store/toastStore';
import { useEventsStore } from '../store/eventsStore';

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

  open(): void {
    this.readyState = READY_STATE.OPEN;
    this.onopen?.(new Event('open'));
  }

  serverClose(code = 1000): void {
    this.readyState = READY_STATE.CLOSED;
    const ev = Object.assign(new Event('close'), { code, wasClean: true });
    this.onclose?.(ev as unknown as Event);
  }
}

afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
  vi.clearAllMocks();
  MockWebSocket.instances.length = 0;
});

describe('useWebSocket onDisconnect 回调（M2）', () => {
  it('Agent 切换和显式重连统一复位生成态、通知断开，并且卸载清理定时器', () => {
    vi.useFakeTimers();
    vi.stubGlobal('WebSocket', MockWebSocket);
    const onDisconnect = vi.fn();
    const { result, rerender, unmount } = renderHook(
      ({ agentId }) => useWebSocket({ agentId, onDisconnect }),
      { initialProps: { agentId: 'first' } },
    );
    act(() => MockWebSocket.instances[MockWebSocket.instances.length - 1].open());
    act(() => { result.current.sendMessage('hello'); });
    expect(result.current.isGenerating).toBe(true);
    rerender({ agentId: 'second' });
    expect(result.current.isGenerating).toBe(false);
    expect(onDisconnect).toHaveBeenCalledTimes(1);
    act(() => vi.advanceTimersByTime(50));
    act(() => MockWebSocket.instances[MockWebSocket.instances.length - 1].open());
    act(() => { result.current.sendMessage('again'); });
    act(() => result.current.reconnect());
    expect(result.current.isGenerating).toBe(false);
    expect(onDisconnect).toHaveBeenCalledTimes(2);
    unmount();
    expect(vi.getTimerCount()).toBe(0);
  });

  it('服务端干净关闭(code=1000)：onDisconnect 被调用且不走 error 分支', async () => {
    vi.stubGlobal('WebSocket', MockWebSocket);
    const onError = vi.fn();
    const onDisconnect = vi.fn();

    renderHook(() =>
      useWebSocket({
        agentId: 'agent-m2',
        timeout: 60,
        onDisconnect,
        onError,
      }),
    );
    await act(async () => {});

    // 连接指向聊天 WS 通道并成功建立
    const ws = MockWebSocket.instances[MockWebSocket.instances.length - 1];
    expect(ws).toBeDefined();
    expect(ws.url).toContain('/ws');
    await act(async () => {
      ws.open();
    });

    // 服务端干净关闭：仅派发 close(1000)
    await act(async () => {
      ws.serverClose(1000);
    });

    expect(onDisconnect).toHaveBeenCalledTimes(1);
    expect(onError).not.toHaveBeenCalled();
  });
});

/** 打开一条 Mock WS 连接并返回它（D6/D9 用例共用） */
async function openMockWs() {
  renderHook(() => useWebSocket({ agentId: 'agent-d6d9' }));
  await act(async () => {});
  const ws = MockWebSocket.instances[MockWebSocket.instances.length - 1];
  await act(async () => {
    ws.open();
  });
  return ws;
}

/** 经 Mock WS 下发一条服务端 JSON 消息 */
async function serverSend(ws: MockWebSocket, payload: unknown) {
  await act(async () => {
    ws.onmessage?.(new MessageEvent('message', { data: JSON.stringify(payload) }));
  });
}

describe('useWebSocket voice.speaker 路由（D6）', () => {
  it('收到 voice.speaker：onSpeaker 回调触发并收到解析后的说话人数据', async () => {
    vi.stubGlobal('WebSocket', MockWebSocket);
    const onSpeaker = vi.fn();

    renderHook(() => useWebSocket({ agentId: 'agent-d6', onSpeaker }));
    await act(async () => {});
    const ws = MockWebSocket.instances[MockWebSocket.instances.length - 1];
    await act(async () => {
      ws.open();
    });
    await serverSend(ws, {
      type: 'voice.speaker',
      data: {
        speaker_status: 'ready',
        speaker_id: 'spk_1',
        speaker_name: '小明',
        speaker_registered: true,
        speaker_conf: 0.93,
      },
    });

    expect(onSpeaker).toHaveBeenCalledTimes(1);
    expect(onSpeaker).toHaveBeenCalledWith({
      speakerId: 'spk_1',
      speakerName: '小明',
      speakerRegistered: true,
      speakerConf: 0.93,
    });
  });
});

describe('useWebSocket 广播事件消费（D9）', () => {
  beforeEach(() => {
    useToastStore.setState({ toasts: [] });
    useEventsStore.setState({ events: [] });
  });

  it('cluster_event 切换/故障类弹 toast（node_joined 不弹）；autonomy_cost_alert 已不再弹；skill_triggered 入事件存档', async () => {
    vi.stubGlobal('WebSocket', MockWebSocket);
    const ws = await openMockWs();

    // 集群切换/故障类主题 → 弹 toast
    await serverSend(ws, {
      type: 'cluster_event',
      data: { topic: 'cluster.failover_started', node_id: 'n1', data: { from_node: 'peer-a' } },
    });
    expect(useToastStore.getState().toasts).toHaveLength(1);
    expect(useToastStore.getState().toasts[0]?.kind).toBe('cluster');
    expect(useToastStore.getState().toasts[0]?.topic).toBe('cluster.failover_started');

    // 拓扑加入类主题 → 不弹（防刷屏）
    await serverSend(ws, {
      type: 'cluster_event',
      data: { topic: 'cluster.node_joined', data: { endpoint: 'peer-b' } },
    });
    expect(useToastStore.getState().toasts).toHaveLength(1);

    // 成本告警事件已随「删除预算记账闸门」移除消费分支 → 不再弹 toast（防回归）
    await serverSend(ws, {
      type: 'autonomy_cost_alert',
      data: { usage_ratio: 0.9, daily_used: 900, limit: 1000, date: '2026-08-28' },
    });
    expect(useToastStore.getState().toasts).toHaveLength(1);

    // skill_triggered → 入有界事件存档（不做 UI）
    await serverSend(ws, {
      type: 'skill_triggered',
      data: { skill_name: 'demo', event_type: 'trigger' },
    });
    expect(useEventsStore.getState().events).toHaveLength(1);
    expect(useEventsStore.getState().events[0]?.type).toBe('skill_triggered');
    expect(useToastStore.getState().toasts).toHaveLength(1);
  });
});

describe('useWebSocket 重连退避（/ws 与 /ws/live 同口径）', () => {
  it('断线后首次重连为 1s 退避（不再是定频 2s），8 次后停止并暴露 reconnectExhausted', () => {
    vi.useFakeTimers();
    // 抖动项 = 0（±30% * 0），使延迟可精确断言
    vi.spyOn(Math, 'random').mockReturnValue(0.5);
    vi.stubGlobal('WebSocket', MockWebSocket);

    const { result } = renderHook(() => useWebSocket({ agentId: 'agent-backoff', timeout: 60 }));
    expect(MockWebSocket.instances.length).toBe(1);
    act(() => MockWebSocket.instances[0].open());
    act(() => MockWebSocket.instances[0].serverClose(1006));

    // 定频 2s 的旧实现会在 2000ms 才重连；新策略 baseDelay=1000ms
    act(() => {
      vi.advanceTimersByTime(999);
    });
    expect(MockWebSocket.instances.length).toBe(1);
    act(() => {
      vi.advanceTimersByTime(1);
    });
    expect(MockWebSocket.instances.length).toBe(2);

    // 跑满退避阶梯（1s/2s/4s/8s/16s/30s…）：8 次自动重连后停止
    for (let i = 0; i < 8; i++) {
      act(() => {
        MockWebSocket.instances[MockWebSocket.instances.length - 1].serverClose(1006);
      });
      act(() => {
        vi.advanceTimersByTime(31000);
      });
    }
    expect(MockWebSocket.instances.length).toBe(9);
    expect(result.current.reconnectExhausted).toBe(true);
    expect(result.current.isConnected).toBe(false);

    // 已停止：再推进时间也不会新建连接
    act(() => {
      vi.advanceTimersByTime(60000);
    });
    expect(MockWebSocket.instances.length).toBe(9);
  });
});

describe('useWebSocket sendDualStream visionFrame 协议扩展（Task 6）', () => {
  async function openWithResult() {
    const { result } = renderHook(() => useWebSocket({ agentId: 'agent-vision' }));
    await act(async () => {});
    const ws = MockWebSocket.instances[MockWebSocket.instances.length - 1];
    await act(async () => {
      ws.open();
    });
    return { result, ws };
  }

  function dualStreamSends(ws: MockWebSocket): Record<string, unknown>[] {
    return ws.send.mock.calls
      .map((c) => JSON.parse(c[0] as string) as Record<string, unknown>)
      .filter((msg) => msg.action === 'voice.dual_stream');
  }

  it('visionFrame 映射为 snake_case 的 data.vision_frame，action 保持 voice.dual_stream', async () => {
    vi.stubGlobal('WebSocket', MockWebSocket);
    const { result, ws } = await openWithResult();

    act(() => {
      result.current.sendDualStream({
        visionFrame: {
          utteranceSeq: 4,
          source: 'screen',
          image: 'data:image/jpeg;base64,AAA',
          ts: 123.5,
        },
      });
    });

    const msgs = dualStreamSends(ws);
    expect(msgs).toHaveLength(1);
    expect(msgs[0]).toEqual({
      action: 'voice.dual_stream',
      data: {
        vision_frame: {
          utterance_seq: 4,
          source: 'screen',
          image: 'data:image/jpeg;base64,AAA',
          ts: 123.5,
        },
      },
    });
    const data = msgs[0].data as Record<string, unknown>;
    expect('visionFrame' in data).toBe(false);
    expect('audio' in data).toBe(false);
  });

  it('visionFrame 缺 utteranceSeq 时省略 utterance_seq 字段', async () => {
    vi.stubGlobal('WebSocket', MockWebSocket);
    const { result, ws } = await openWithResult();

    act(() => {
      result.current.sendDualStream({
        visionFrame: {
          source: 'camera',
          image: 'data:image/jpeg;base64,BBB',
          ts: 1.25,
        },
      });
    });

    const msgs = dualStreamSends(ws);
    expect(msgs).toHaveLength(1);
    const data = msgs[0].data as { vision_frame: Record<string, unknown> };
    expect('utterance_seq' in data.vision_frame).toBe(false);
    expect(data.vision_frame).toEqual({
      source: 'camera',
      image: 'data:image/jpeg;base64,BBB',
      ts: 1.25,
    });
  });

  it('未传 visionFrame 时既有 payload 序列化逐字节不变（不含 vision_frame）', async () => {
    vi.stubGlobal('WebSocket', MockWebSocket);
    const { result, ws } = await openWithResult();

    act(() => {
      result.current.sendDualStream({
        type: 'init',
        session_id: 'sess-1',
        agent_id: 'agent-1',
        request_id: 'req-1',
      });
    });

    const raw = ws.send.mock.calls
      .map((c) => c[0] as string)
      .find((payload) => payload.includes('voice.dual_stream'));
    expect(raw).toBe(
      JSON.stringify({
        action: 'voice.dual_stream',
        data: { type: 'init', session_id: 'sess-1', agent_id: 'agent-1', request_id: 'req-1' },
      }),
    );
    expect(raw).not.toContain('vision_frame');
  });
});

describe('DualStreamPayload 类型契约收紧（O-1）', () => {
  it('既有 init/audio/end 形态保持必填约束；视觉帧分支仅需 visionFrame', () => {
    // 既有形态：四个必填字段齐全可通过类型检查
    const legacyInit: DualStreamPayload = {
      type: 'init',
      session_id: 'sess-1',
      agent_id: 'agent-1',
      request_id: 'req-1',
    };
    const legacyAudio: DualStreamPayload = {
      type: 'audio',
      audio: 'QUJD',
      session_id: 'sess-1',
      agent_id: 'agent-1',
      request_id: 'req-2',
    };
    // 视觉帧分支：只携带 visionFrame 合法
    const visionOnly: DualStreamPayload = {
      visionFrame: { source: 'screen', image: 'data:image/jpeg;base64,AAA', ts: 1.5 },
    };
    // 既有形态漏传任一必填字段必须在编译期报错（typecheck 阶段由 @ts-expect-error 校验）
    // @ts-expect-error 既有形态漏传 request_id 必须编译期报错
    const missingRequestId: DualStreamPayload = {
      type: 'init',
      session_id: 'sess-1',
      agent_id: 'agent-1',
    };
    // @ts-expect-error 既有形态漏传 type 必须编译期报错
    const missingType: DualStreamPayload = {
      session_id: 'sess-1',
      agent_id: 'agent-1',
      request_id: 'req-3',
    };
    // @ts-expect-error 既有形态漏传 session_id 必须编译期报错
    const missingSessionId: DualStreamPayload = {
      type: 'end',
      agent_id: 'agent-1',
      request_id: 'req-4',
    };

    expect(legacyInit.type).toBe('init');
    expect('audio' in legacyAudio && legacyAudio.audio).toBe('QUJD');
    expect('visionFrame' in visionOnly).toBe(true);
    expect(missingRequestId).toBeDefined();
    expect(missingType).toBeDefined();
    expect(missingSessionId).toBeDefined();
  });
});
