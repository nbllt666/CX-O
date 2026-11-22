/**
 * dream 域客户端（DreamTalk）单测。
 *
 * 覆盖 10 个方法：
 *   getHealth / startSession / listSessions / getSession / sendMessage /
 *   wake / getRecall / listRecalls / getConfig / updateConfig
 *
 * 验证口径：
 * - URL / method / params / data 与后端路由契约一致；
 * - 查询类失败返回 null（UI 降级），变更类失败抛归一化错误；
 * - 写端点不自行拼装鉴权头，x-api-key 由 base.ts 拦截器统一注入。
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { dreamApi } from './dream';
import { request, normalizeError } from '../base';
import type {
  DreamTalkConfig,
  DreamTalkRecall,
  DreamTalkSession,
  DreamTalkSessionView,
  DreamTalkStatus,
} from '../types';

vi.mock('../base', () => ({
  request: vi.fn(),
  normalizeError: vi.fn(
    (error: unknown) => new Error(`归一化错误: ${(error as Error)?.message ?? '未知'}`),
  ),
}));

const requestMock = request as unknown as ReturnType<typeof vi.fn>;
const normalizeErrorMock = normalizeError as unknown as ReturnType<typeof vi.fn>;

const HEALTH: DreamTalkStatus = {
  status: 'ok',
  enabled: true,
  contract_version: '1.0',
  sessions: 3,
};

const SESSION: DreamTalkSession = {
  id: 's1',
  agent_id: 'default',
  created_at: '2026-11-22T00:00:00Z',
  mode: 'memory',
  mode_reason: '今日有 3 条边缘记忆',
  status: 'active',
  title: '',
  summary: '',
  emotion_residue: { valence: 0, arousal: 0 },
  ended_at: null,
  turn_count: 2,
};

const VIEW: DreamTalkSessionView = {
  session: SESSION,
  turns: [
    {
      id: 't1',
      session_id: 's1',
      seq: 1,
      speaker: 'director',
      content: '门在呼吸',
      flagged: false,
      created_at: '2026-11-22T00:00:01Z',
    },
  ],
  recall: null,
};

const RECALL: DreamTalkRecall = {
  session_id: 's1',
  created_at: '2026-11-22T00:00:00Z',
  mode: 'memory',
  title: '门后的潮汐',
  summary: '你在门后发现一片缓慢退去的海。',
  emotion_residue: { valence: 0.4, arousal: 0.2 },
};

const CONFIG: DreamTalkConfig = {
  enabled: true,
  model: 'dream',
  dreamer_model: '',
  director_model: '',
  max_rounds: 8,
  context_turns: 16,
  mode_weights: 'memory=0.5,wild=0.3,dreamless=0.2',
  director_temperature: 0.85,
  dreamer_temperature: 0.9,
  wild_director_temperature: 1.0,
  wild_dreamer_temperature: 1.1,
  db_dir: 'data',
  db_filename: 'dreamtalk.db',
  recall_limit: 20,
  summary_title_max_chars: 12,
  summary_max_chars: 120,
};

beforeEach(() => {
  requestMock.mockReset();
  normalizeErrorMock.mockClear();
});

afterEach(() => {
  vi.clearAllMocks();
});

describe('dreamApi 请求形状', () => {
  it('getHealth：GET /api/dreamtalk/health', async () => {
    requestMock.mockResolvedValue(HEALTH);
    await expect(dreamApi.getHealth()).resolves.toEqual(HEALTH);
    expect(requestMock).toHaveBeenCalledWith({ url: '/api/dreamtalk/health' });
  });

  it('startSession：POST /sessions，mode 进 body、agent_id 进 params', async () => {
    requestMock.mockResolvedValue(VIEW);
    await expect(dreamApi.startSession('wild', 'agent-7')).resolves.toEqual(VIEW);
    expect(requestMock).toHaveBeenCalledWith({
      url: '/api/dreamtalk/sessions',
      method: 'post',
      params: { agent_id: 'agent-7' },
      data: { mode: 'wild' },
    });
  });

  it('startSession：缺省 agent 回落 default', async () => {
    requestMock.mockResolvedValue(VIEW);
    await dreamApi.startSession('auto');
    expect(requestMock).toHaveBeenCalledWith({
      url: '/api/dreamtalk/sessions',
      method: 'post',
      params: { agent_id: 'default' },
      data: { mode: 'auto' },
    });
  });

  it('listSessions：GET /sessions 并解包 items', async () => {
    requestMock.mockResolvedValue({ items: [SESSION] });
    await expect(dreamApi.listSessions('agent-2')).resolves.toEqual([SESSION]);
    expect(requestMock).toHaveBeenCalledWith({
      url: '/api/dreamtalk/sessions',
      params: { agent_id: 'agent-2' },
    });
  });

  it('listSessions：items 缺失时返回空数组', async () => {
    requestMock.mockResolvedValue({});
    await expect(dreamApi.listSessions()).resolves.toEqual([]);
  });

  it('getSession：会话 id 经 encodeURIComponent 编码', async () => {
    requestMock.mockResolvedValue(VIEW);
    await dreamApi.getSession('a/b c', 'agent-1');
    expect(requestMock).toHaveBeenCalledWith({
      url: '/api/dreamtalk/sessions/a%2Fb%20c',
      params: { agent_id: 'agent-1' },
    });
  });

  it('sendMessage：POST /message，content 进 body', async () => {
    requestMock.mockResolvedValue(VIEW);
    await dreamApi.sendMessage('s1', '我伸手推开那扇门', 'default');
    expect(requestMock).toHaveBeenCalledWith({
      url: '/api/dreamtalk/sessions/s1/message',
      method: 'post',
      params: { agent_id: 'default' },
      data: { content: '我伸手推开那扇门' },
    });
  });

  it('wake：POST /wake', async () => {
    requestMock.mockResolvedValue({ ...VIEW, session: { ...SESSION, status: 'ended' } });
    await dreamApi.wake('s1', 'default');
    expect(requestMock).toHaveBeenCalledWith({
      url: '/api/dreamtalk/sessions/s1/wake',
      method: 'post',
      params: { agent_id: 'default' },
    });
  });

  it('getRecall：GET /recall', async () => {
    requestMock.mockResolvedValue(RECALL);
    await expect(dreamApi.getRecall('s1', 'default')).resolves.toEqual(RECALL);
    expect(requestMock).toHaveBeenCalledWith({
      url: '/api/dreamtalk/sessions/s1/recall',
      params: { agent_id: 'default' },
    });
  });

  it('listRecalls：GET /recall 并解包 items', async () => {
    requestMock.mockResolvedValue({ items: [RECALL] });
    await expect(dreamApi.listRecalls('default')).resolves.toEqual([RECALL]);
    expect(requestMock).toHaveBeenCalledWith({
      url: '/api/dreamtalk/recall',
      params: { agent_id: 'default' },
    });
  });

  it('listRecalls：items 缺失时返回空数组', async () => {
    requestMock.mockResolvedValue({});
    await expect(dreamApi.listRecalls()).resolves.toEqual([]);
  });

  it('getConfig：GET /config', async () => {
    requestMock.mockResolvedValue(CONFIG);
    await expect(dreamApi.getConfig()).resolves.toEqual(CONFIG);
    expect(requestMock).toHaveBeenCalledWith({ url: '/api/dreamtalk/config' });
  });

  it('updateConfig：PUT /config，partial 原样进 body', async () => {
    requestMock.mockResolvedValue({ ...CONFIG, max_rounds: 9 });
    await expect(dreamApi.updateConfig({ max_rounds: 9 })).resolves.toEqual({
      ...CONFIG,
      max_rounds: 9,
    });
    expect(requestMock).toHaveBeenCalledWith({
      url: '/api/dreamtalk/config',
      method: 'put',
      data: { max_rounds: 9 },
    });
  });
});

describe('dreamApi 失败降级', () => {
  const QUERY_CASES: Array<[string, () => Promise<unknown>]> = [
    ['getHealth', () => dreamApi.getHealth()],
    ['listSessions', () => dreamApi.listSessions()],
    ['getSession', () => dreamApi.getSession('s1')],
    ['getRecall', () => dreamApi.getRecall('s1')],
    ['listRecalls', () => dreamApi.listRecalls()],
    ['getConfig', () => dreamApi.getConfig()],
  ];

  it.each(QUERY_CASES)('查询方法 %s 失败返回 null', async (_name, call) => {
    requestMock.mockRejectedValue(new Error('后端离线'));
    await expect(call()).resolves.toBeNull();
  });

  const MUTATION_CASES: Array<[string, () => Promise<unknown>]> = [
    ['startSession', () => dreamApi.startSession('auto')],
    ['sendMessage', () => dreamApi.sendMessage('s1', '继续')],
    ['wake', () => dreamApi.wake('s1')],
    ['updateConfig', () => dreamApi.updateConfig({ max_rounds: 9 })],
  ];

  it.each(MUTATION_CASES)('变更方法 %s 失败抛归一化错误', async (_name, call) => {
    requestMock.mockRejectedValue(new Error('原始失败'));
    await expect(call()).rejects.toThrow('归一化错误: 原始失败');
  });
});

describe('dreamApi 鉴权透传', () => {
  const WRITE_CASES: Array<[string, () => Promise<unknown>, string]> = [
    ['startSession', () => dreamApi.startSession('memory'), 'post'],
    ['sendMessage', () => dreamApi.sendMessage('s1', '你好'), 'post'],
    ['wake', () => dreamApi.wake('s1'), 'post'],
    ['updateConfig', () => dreamApi.updateConfig({ max_rounds: 9 }), 'put'],
  ];

  it.each(WRITE_CASES)(
    '%s 不自行拼装鉴权头，交由 base 拦截器注入 x-api-key',
    async (_name, call, method) => {
      requestMock.mockResolvedValue({});
      await call();
      const config = requestMock.mock.calls[0][0] as {
        method?: string;
        headers?: Record<string, string>;
      };
      expect(config.method).toBe(method);
      expect(config.headers).toBeUndefined();
    },
  );
});
