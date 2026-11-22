/**
 * DreamPage 交互测试（DreamTalk 改造版）。
 *
 * agents / dream / physio 三个域客户端整体打桩，覆盖：
 * - 入睡面板（模式选择 + 记忆素材自动采集提示）
 * - 创建会话后回合流渲染
 * - 醒者插话与「继续做梦」（空内容）
 * - 醒来视图只展示摘要，「查看梦境档案」显式切换原文
 * - 无梦视图不展示继续/插话输入
 * - 历史会话列表与「只看梦醒摘要」切换
 * - 设置保存调用 updateConfig
 * - 「旧版生理信号」折叠区保留且可保存
 */
import { describe, it, expect, beforeAll, afterEach, vi } from 'vitest';
import { render, screen, fireEvent, cleanup, waitFor } from '@testing-library/react';

import DreamPage from './DreamPage';
import i18n from '../../i18n';
import { agentsApi } from '@/api/clients/agents';
import { dreamApi } from '@/api/clients/dream';
import { physioApi } from '@/api/clients/physio';
import type {
  DreamTalkConfig,
  DreamTalkRecall,
  DreamTalkSession,
  DreamTalkSessionView,
  PhysioConfig,
} from '@/api/types';

vi.mock('@/api/clients/agents', () => ({
  agentsApi: { getAgents: vi.fn() },
}));

vi.mock('@/api/clients/dream', () => ({
  dreamApi: {
    getHealth: vi.fn(),
    startSession: vi.fn(),
    listSessions: vi.fn(),
    getSession: vi.fn(),
    sendMessage: vi.fn(),
    wake: vi.fn(),
    getRecall: vi.fn(),
    listRecalls: vi.fn(),
    getConfig: vi.fn(),
    updateConfig: vi.fn(),
  },
}));

vi.mock('@/api/clients/physio', () => ({
  physioApi: {
    getStatus: vi.fn(),
    getSleep: vi.fn(),
    getDevices: vi.fn(),
    forgetDevice: vi.fn(),
    getConfig: vi.fn(),
    updateConfig: vi.fn(),
    clear: vi.fn(),
  },
}));

const mockedDream = vi.mocked(dreamApi);
const mockedPhysio = vi.mocked(physioApi);
const mockedAgents = vi.mocked(agentsApi);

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

const PHYSIO_CONFIG: PhysioConfig = {
  enabled: false,
  backend: 'ble',
  device_name_hint: '',
  device_fingerprint: null,
  scan_timeout_sec: 10,
  reconnect_interval_sec: 30,
  base_drop_ratio: 0.1,
  base_drop_confirm_min: 2,
  hr_stability_threshold: 5,
  base_hr_learning: true,
  store_raw_hr: false,
};

const ACTIVE_VIEW: DreamTalkSessionView = {
  session: {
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
  },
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
    {
      id: 't2',
      session_id: 's1',
      seq: 2,
      speaker: 'dreamer',
      content: '我走了进去',
      flagged: false,
      created_at: '2026-11-22T00:00:02Z',
    },
  ],
  recall: null,
};

/** 插话后：醒者 → 导演 → 梦者 */
const INTERJECTED_VIEW: DreamTalkSessionView = {
  session: { ...ACTIVE_VIEW.session, turn_count: 5 },
  turns: [
    ...ACTIVE_VIEW.turns,
    {
      id: 't3',
      session_id: 's1',
      seq: 3,
      speaker: 'awakened',
      content: '我伸手推开那扇门',
      flagged: false,
      created_at: '2026-11-22T00:00:03Z',
    },
    {
      id: 't4',
      session_id: 's1',
      seq: 4,
      speaker: 'director',
      content: '门后是一段缓慢的潮声',
      flagged: false,
      created_at: '2026-11-22T00:00:04Z',
    },
  ],
  recall: null,
};

const ENDED_VIEW: DreamTalkSessionView = {
  session: {
    ...ACTIVE_VIEW.session,
    status: 'ended',
    title: '门后的潮汐',
    summary: '你在门后发现一片缓慢退去的海。',
    emotion_residue: { valence: 0.4, arousal: 0.2 },
    ended_at: '2026-11-22T00:10:00Z',
  },
  turns: ACTIVE_VIEW.turns,
  recall: {
    session_id: 's1',
    created_at: '2026-11-22T00:00:00Z',
    mode: 'memory',
    title: '门后的潮汐',
    summary: '你在门后发现一片缓慢退去的海。',
    emotion_residue: { valence: 0.4, arousal: 0.2 },
  },
};

const DREAMLESS_VIEW: DreamTalkSessionView = {
  session: {
    id: 's2',
    agent_id: 'default',
    created_at: '2026-11-22T01:00:00Z',
    mode: 'dreamless',
    mode_reason: '无记忆素材且天马行空权重为 0',
    status: 'ended',
    title: '今夜无梦',
    summary: '今夜没有留下梦。',
    emotion_residue: { valence: 0, arousal: 0 },
    ended_at: '2026-11-22T01:00:01Z',
    turn_count: 0,
  },
  turns: [],
  recall: null,
};

const SESSION_SUMMARY: DreamTalkSession = {
  id: 's1',
  agent_id: 'default',
  created_at: '2026-11-22T00:00:00Z',
  mode: 'memory',
  mode_reason: '今日有 3 条边缘记忆',
  status: 'ended',
  title: '门后的潮汐',
  summary: '你在门后发现一片缓慢退去的海。',
  emotion_residue: { valence: 0.4, arousal: 0.2 },
  ended_at: '2026-11-22T00:10:00Z',
  turn_count: 2,
};

const RECALL_ITEM: DreamTalkRecall = {
  session_id: 's1',
  created_at: '2026-11-22T00:00:00Z',
  mode: 'memory',
  title: '退潮的海',
  summary: '潮水退去后只剩潮湿的沙。',
  emotion_residue: { valence: 0.2, arousal: 0.1 },
};

beforeAll(async () => {
  await i18n.changeLanguage('zh-CN');
});

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

/** 默认桩：健康、空历史、配置与生理信号均可用 */
function prepareMocks() {
  mockedAgents.getAgents.mockResolvedValue([]);
  mockedDream.getHealth.mockResolvedValue({
    status: 'ok',
    enabled: true,
    contract_version: '1.0',
    sessions: 0,
  });
  mockedDream.listSessions.mockResolvedValue([]);
  mockedDream.listRecalls.mockResolvedValue([]);
  mockedDream.getConfig.mockResolvedValue(CONFIG);
  mockedPhysio.getStatus.mockResolvedValue({ status: 'disabled' });
  mockedPhysio.getConfig.mockResolvedValue(PHYSIO_CONFIG);
  mockedPhysio.updateConfig.mockResolvedValue({ ...PHYSIO_CONFIG, enabled: true });
}

describe('DreamPage 入睡与共演', () => {
  it('入睡面板展示记忆自动采集提示，并可按选择模式创建会话', async () => {
    prepareMocks();
    mockedDream.startSession.mockResolvedValue(ACTIVE_VIEW);

    render(<DreamPage />);

    // 记忆素材提示与四个模式选项
    expect(
      await screen.findByText(/记忆素材由 CX-O 记忆系统自动采集/),
    ).toBeInTheDocument();
    expect(screen.getByRole('button', { name: '自动' })).toBeInTheDocument();
    expect(screen.getByRole('button', { name: '记忆梦' })).toBeInTheDocument();
    expect(screen.getByRole('button', { name: '天马行空' })).toBeInTheDocument();
    expect(screen.getByRole('button', { name: '一夜无梦' })).toBeInTheDocument();

    fireEvent.click(screen.getByRole('button', { name: '天马行空' }));
    fireEvent.click(screen.getByRole('button', { name: '入睡' }));

    await waitFor(() =>
      expect(mockedDream.startSession).toHaveBeenCalledWith('wild', 'default'),
    );
  });

  it('创建会话后开局即渲染回合流（导演 + 梦者）', async () => {
    prepareMocks();
    mockedDream.startSession.mockResolvedValue(ACTIVE_VIEW);

    render(<DreamPage />);

    fireEvent.click(await screen.findByRole('button', { name: '入睡' }));

    await waitFor(() => expect(screen.getByText('门在呼吸')).toBeInTheDocument());
    expect(screen.getByText('我走了进去')).toBeInTheDocument();
    expect(screen.getByText('潜意识')).toBeInTheDocument();
    expect(screen.getByText('梦者')).toBeInTheDocument();
    expect(screen.getByText(/今日有 3 条边缘记忆/)).toBeInTheDocument();
  });
});

describe('DreamPage 插话与继续做梦', () => {
  it('醒者插话后调用 sendMessage 并渲染新回合', async () => {
    prepareMocks();
    mockedDream.startSession.mockResolvedValue(ACTIVE_VIEW);
    mockedDream.sendMessage.mockResolvedValue(INTERJECTED_VIEW);

    render(<DreamPage />);
    fireEvent.click(await screen.findByRole('button', { name: '入睡' }));
    await waitFor(() => expect(screen.getByText('门在呼吸')).toBeInTheDocument());

    const input = screen.getByPlaceholderText('以醒者身份说一句话（留空则继续做梦）');
    fireEvent.change(input, { target: { value: '我伸手推开那扇门' } });
    fireEvent.click(screen.getByRole('button', { name: '插话' }));

    await waitFor(() =>
      expect(mockedDream.sendMessage).toHaveBeenCalledWith(
        's1',
        '我伸手推开那扇门',
        'default',
      ),
    );
    await waitFor(() =>
      expect(screen.getByText('我伸手推开那扇门')).toBeInTheDocument(),
    );
    expect(screen.getByText('门后是一段缓慢的潮声')).toBeInTheDocument();
  });

  it('「继续做梦」以空内容推进一轮', async () => {
    prepareMocks();
    mockedDream.startSession.mockResolvedValue(ACTIVE_VIEW);
    mockedDream.sendMessage.mockResolvedValue(INTERJECTED_VIEW);

    render(<DreamPage />);
    fireEvent.click(await screen.findByRole('button', { name: '入睡' }));
    await waitFor(() => expect(screen.getByText('门在呼吸')).toBeInTheDocument());

    fireEvent.click(screen.getByRole('button', { name: '继续做梦' }));

    await waitFor(() =>
      expect(mockedDream.sendMessage).toHaveBeenCalledWith('s1', '', 'default'),
    );
  });
});

describe('DreamPage 醒来视图', () => {
  it('醒来默认只展示摘要与情绪残留，档案需显式切换', async () => {
    prepareMocks();
    mockedDream.startSession.mockResolvedValue(ACTIVE_VIEW);
    mockedDream.wake.mockResolvedValue(ENDED_VIEW);

    render(<DreamPage />);
    fireEvent.click(await screen.findByRole('button', { name: '入睡' }));
    await waitFor(() => expect(screen.getByText('门在呼吸')).toBeInTheDocument());

    fireEvent.click(screen.getByRole('button', { name: '醒来' }));

    await waitFor(() => expect(screen.getByText('梦醒')).toBeInTheDocument());
    expect(screen.getByText('门后的潮汐')).toBeInTheDocument();
    expect(screen.getByText('你在门后发现一片缓慢退去的海。')).toBeInTheDocument();
    expect(screen.getByText('情绪效价')).toBeInTheDocument();
    expect(screen.getByText('唤醒度')).toBeInTheDocument();
    // 梦境原文默认不展示
    expect(screen.queryByText('门在呼吸')).not.toBeInTheDocument();

    // 显式打开档案后展示原文
    fireEvent.click(screen.getByRole('button', { name: '查看梦境档案' }));
    await waitFor(() => expect(screen.getByText('门在呼吸')).toBeInTheDocument());

    // 收起档案后再次隐藏
    fireEvent.click(screen.getByRole('button', { name: '收起梦境档案' }));
    await waitFor(() => expect(screen.queryByText('门在呼吸')).not.toBeInTheDocument());
  });
});

describe('DreamPage 无梦视图', () => {
  it('展示今夜无梦与判定原因，不提供继续/插话输入', async () => {
    prepareMocks();
    mockedDream.startSession.mockResolvedValue(DREAMLESS_VIEW);

    render(<DreamPage />);
    fireEvent.click(await screen.findByRole('button', { name: '入睡' }));

    await waitFor(() => expect(screen.getByText('今夜无梦')).toBeInTheDocument());
    expect(screen.getByText(/无记忆素材且天马行空权重为 0/)).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: '继续做梦' })).not.toBeInTheDocument();
    expect(
      screen.queryByPlaceholderText('以醒者身份说一句话（留空则继续做梦）'),
    ).not.toBeInTheDocument();

    // 「再来一晚」回到入睡面板
    fireEvent.click(screen.getByRole('button', { name: '再来一晚' }));
    await waitFor(() =>
      expect(screen.getByRole('button', { name: '入睡' })).toBeInTheDocument(),
    );
  });
});

describe('DreamPage 历史侧栏', () => {
  it('会话列表与「只看梦醒摘要」切换，并可按摘要打开档案', async () => {
    prepareMocks();
    mockedDream.listSessions.mockResolvedValue([SESSION_SUMMARY]);
    mockedDream.listRecalls.mockResolvedValue([RECALL_ITEM]);
    mockedDream.getSession.mockResolvedValue(ENDED_VIEW);

    render(<DreamPage />);

    // 会话列表（标题 + 状态）
    expect(await screen.findByText('门后的潮汐')).toBeInTheDocument();
    expect(screen.getByText('已结束')).toBeInTheDocument();

    // 切换为只看梦醒摘要
    fireEvent.click(screen.getByRole('button', { name: '只看梦醒摘要' }));
    expect(await screen.findByText('退潮的海')).toBeInTheDocument();

    // 点击摘要项打开梦境档案
    fireEvent.click(screen.getByText('退潮的海'));
    await waitFor(() =>
      expect(mockedDream.getSession).toHaveBeenCalledWith('s1', 'default'),
    );
    await waitFor(() => expect(screen.getByText('梦醒')).toBeInTheDocument());
  });
});

describe('DreamPage 设置与生理信号', () => {
  it('修改设置后保存调用 updateConfig', async () => {
    prepareMocks();
    mockedDream.updateConfig.mockResolvedValue({ ...CONFIG, max_rounds: 12 });

    render(<DreamPage />);

    const numberInputs = await screen.findAllByRole('spinbutton');
    // 第一个即 max_rounds
    fireEvent.change(numberInputs[0], { target: { value: '12' } });

    const saveButtons = screen.getAllByRole('button', { name: '保存' });
    fireEvent.click(saveButtons[0]);

    await waitFor(() =>
      expect(mockedDream.updateConfig).toHaveBeenCalledWith(
        expect.objectContaining({ max_rounds: 12 }),
      ),
    );
    expect(await screen.findByText('已保存')).toBeInTheDocument();
  });

  it('保留「旧版生理信号」折叠区并可保存启用状态', async () => {
    prepareMocks();

    render(<DreamPage />);

    expect(await screen.findByText('旧版生理信号')).toBeInTheDocument();
    await waitFor(() => expect(mockedPhysio.getStatus).toHaveBeenCalled());

    fireEvent.click(screen.getByRole('checkbox'));
    const saveButtons = screen.getAllByRole('button', { name: '保存' });
    fireEvent.click(saveButtons[saveButtons.length - 1]);

    await waitFor(() =>
      expect(mockedPhysio.updateConfig).toHaveBeenCalledWith({ enabled: true }),
    );
  });
});
