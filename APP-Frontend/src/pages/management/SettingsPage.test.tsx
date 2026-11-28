import { describe, it, expect, beforeAll, beforeEach, afterEach, vi } from 'vitest';
import { render, screen, fireEvent, cleanup, waitFor } from '@testing-library/react';
import SettingsPage from './SettingsPage';
import i18n from '../../i18n';
import { useSettingsStore } from '@/store/settingsStore';
import { useAudioStore } from '@/store/audioStore';
import { useCaptureStore } from '@/store/captureStore';
import { STORAGE_KEYS } from '@/api/base';

/**
 * SettingsPage 五区块渲染冒烟 + 交互单测（GN-004 观察项补强：此前无测试看守设置页内容）。
 * healthApi 打桩避免真实网络；fetch 仅在后端地址保存用例中按桩返回。
 */
vi.mock('@/api/clients/health', () => ({
  healthApi: {
    getLiveClientStatus: vi.fn().mockResolvedValue({ status: 'disconnected', connected: false }),
    disconnectLiveClient: vi.fn().mockResolvedValue(undefined),
    getHealth: vi.fn().mockResolvedValue({ status: 'ok' }),
  },
}));

vi.mock('@/api/clients/config', () => ({
  configApi: {
    getConfig: vi.fn().mockResolvedValue({ status: 'success', config: {} }),
    getGraphConfig: vi.fn().mockResolvedValue({ status: 'success', config: {} }),
    updateConfig: vi.fn().mockResolvedValue(undefined),
  },
}));

vi.mock('@/api/clients/graph', () => ({
  graphApi: {
    getGraphHealthV2: vi.fn().mockResolvedValue({ database: 'unknown', semantic: 'unknown', overall: 'unknown' }),
    getGraphStatsV2: vi.fn().mockResolvedValue({ node_count: 0, edge_count: 0 }),
  },
}));

vi.mock('@/api/clients/service', () => ({
  serviceApi: {
    getServiceLogs: vi.fn().mockResolvedValue({ logs: '' }),
    startService: vi.fn().mockResolvedValue({ status: 'started' }),
    stopService: vi.fn().mockResolvedValue({ status: 'stopped' }),
    restartService: vi.fn().mockResolvedValue({ status: 'restarted' }),
  },
}));

vi.mock('@/api/clients/cxfc', () => ({
  cxfcApi: {
    getCxfcPlugins: vi.fn().mockResolvedValue([]),
    getCxfcSkills: vi.fn().mockResolvedValue([]),
    discoverCxfcPlugins: vi.fn().mockResolvedValue({ remote: [] }),
    connectCxfcPlugin: vi.fn().mockResolvedValue({ status: 'success', plugin_id: 'p1' }),
    disconnectCxfcPlugin: vi.fn().mockResolvedValue({ status: 'success' }),
    refreshCxfcPlugin: vi.fn().mockResolvedValue({ status: 'success' }),
  },
}));

// tuner 打桩为「未启用」：getStats 返回 null（Tuner 离线），确保进化节优雅降级而非崩溃
vi.mock('@/api/clients/tuner', () => ({
  tunerApi: {
    health: vi.fn().mockResolvedValue(false),
    getStats: vi.fn().mockResolvedValue(null),
    getTrainStatus: vi.fn().mockResolvedValue(null),
    listAdapters: vi.fn().mockResolvedValue(null),
    trigger: vi.fn().mockRejectedValue(new Error('offline')),
    applyAdapter: vi.fn().mockRejectedValue(new Error('offline')),
    deleteAdapter: vi.fn().mockResolvedValue({ deleted: true }),
  },
}));

describe('SettingsPage 五区块', () => {
  beforeAll(async () => {
    await i18n.changeLanguage('zh-CN');
  });

  beforeEach(() => {
    localStorage.clear();
    useSettingsStore.getState().setAvatarType('none');
    useAudioStore.setState({
      micEnabled: false,
      ttsVolume: 1,
      micGain: 1,
      danmakuVoiceEnabled: false,
    });
    useCaptureStore.setState({
      screenActive: false,
      cameraActive: false,
      visionEnabled: false,
      frameMode: 'interval',
      frameIntervalSec: 5,
      frameDutyCycle: 50,
    });
  });

  afterEach(() => {
    cleanup(); // vitest globals:false，RTL 自动清理不生效，需显式卸载
    vi.unstubAllGlobals();
  });

  it('渲染五个配置区块标题且不含占位文案', async () => {
    render(<SettingsPage />);
    expect(screen.getByRole('heading', { name: '虚拟形象' })).toBeInTheDocument();
    expect(screen.getByRole('heading', { name: '直播' })).toBeInTheDocument();
    expect(screen.getByRole('heading', { name: '后端地址' })).toBeInTheDocument();
    expect(screen.getByRole('heading', { name: '音频' })).toBeInTheDocument();
    expect(screen.getByRole('heading', { name: '视觉采集' })).toBeInTheDocument();
    expect(screen.queryByText(/页面建设中/)).not.toBeInTheDocument();
    // 直播区块异步查询（已打桩）回落到未连接态
    expect(await screen.findByText('未连接')).toBeInTheDocument();
  });

  it('渲染新增五个配置区块（LLM/向量/图/服务/插件）标题', async () => {
    render(<SettingsPage />);
    expect(screen.getByRole('heading', { name: '语言模型' })).toBeInTheDocument();
    expect(screen.getByRole('heading', { name: '向量存储' })).toBeInTheDocument();
    expect(screen.getByRole('heading', { name: '图数据库' })).toBeInTheDocument();
    expect(screen.getByRole('heading', { name: '后端服务' })).toBeInTheDocument();
    expect(screen.getByRole('heading', { name: 'CXFC 插件' })).toBeInTheDocument();
  });

  it('渲染进化实验室分区：Tuner 未启用时优雅降级展示而非崩溃', async () => {
    render(<SettingsPage />);
    expect(screen.getByRole('heading', { name: '进化实验室' })).toBeInTheDocument();
    // getStats 打桩返回 null（Tuner 离线）→ 降级展示「Tuner 未在线」
    expect(await screen.findByText('Tuner 未在线')).toBeInTheDocument();
  });

  it('LLM 区块展示默认模型与推理参数并支持保存', async () => {
    const { configApi } = await import('@/api/clients/config');
    render(<SettingsPage />);
    // 默认模型区块存在
    expect(screen.getByText('默认模型')).toBeInTheDocument();
    expect(screen.getByText('模型参数')).toBeInTheDocument();
    // 等待后端健康探测完成、保存按钮可用后触发保存
    const saveBtn = (await screen.findAllByRole('button', { name: '保存配置' }))[0];
    await waitFor(() => expect(saveBtn).toBeEnabled());
    fireEvent.click(saveBtn);
    await waitFor(() => expect(configApi.updateConfig).toHaveBeenCalled());
  });

  it('向量区块展示后端与嵌入字段并支持保存', async () => {
    const { configApi } = await import('@/api/clients/config');
    render(<SettingsPage />);
    expect(screen.getByText('向量后端')).toBeInTheDocument();
    expect(screen.getByText('嵌入模型')).toBeInTheDocument();
    // 向量区块为第二个保存按钮（LLM/向量/图）
    const saveBtn = (await screen.findAllByRole('button', { name: '保存配置' }))[1];
    await waitFor(() => expect(saveBtn).toBeEnabled());
    fireEvent.click(saveBtn);
    await waitFor(() => expect(configApi.updateConfig).toHaveBeenCalled());
  });

  it('服务区块展示运行状态与管理按钮', async () => {
    render(<SettingsPage />);
    expect(screen.getByText('端口')).toBeInTheDocument();
    expect(screen.getByText('服务日志')).toBeInTheDocument();
    // 待后端健康探测完成后展示重启/停止而非启动
    expect(await screen.findByRole('button', { name: '重启' })).toBeInTheDocument();
    expect(screen.getByRole('button', { name: '停止' })).toBeInTheDocument();
  });

  it('重启/停止服务：点击按钮不立即调用 API，确认后才调用', async () => {
    const { serviceApi } = await import('@/api/clients/service');
    const restart = serviceApi.restartService as ReturnType<typeof vi.fn>;
    const stop = serviceApi.stopService as ReturnType<typeof vi.fn>;
    restart.mockClear();
    stop.mockClear();
    render(<SettingsPage />);

    // 重启：点击只开确认框，不动 API
    fireEvent.click(await screen.findByRole('button', { name: '重启' }));
    expect(restart).not.toHaveBeenCalled();
    expect(screen.getByRole('dialog')).toHaveTextContent('操作对象');
    fireEvent.click(screen.getByRole('button', { name: '确认重启' }));
    await waitFor(() => expect(restart).toHaveBeenCalledTimes(1));

    // 停止：同样先确认后调用
    fireEvent.click(screen.getByRole('button', { name: '停止' }));
    expect(stop).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole('button', { name: '确认停止' }));
    await waitFor(() => expect(stop).toHaveBeenCalledTimes(1));
  });

  it('停止服务：取消确认不调用 API', async () => {
    const { serviceApi } = await import('@/api/clients/service');
    const stop = serviceApi.stopService as ReturnType<typeof vi.fn>;
    stop.mockClear();
    render(<SettingsPage />);

    fireEvent.click(await screen.findByRole('button', { name: '停止' }));
    fireEvent.click(screen.getByRole('button', { name: '取消' }));
    expect(stop).not.toHaveBeenCalled();
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
  });

  it('清除管理密钥：点击不立即清除，确认后才清除', async () => {
    localStorage.setItem(STORAGE_KEYS.adminKey, 'local-secret');
    render(<SettingsPage />);

    fireEvent.click(await screen.findByRole('button', { name: '清除' }));
    expect(localStorage.getItem(STORAGE_KEYS.adminKey)).toBe('local-secret');
    expect(screen.getByRole('dialog')).toHaveTextContent('操作对象');

    fireEvent.click(screen.getByRole('button', { name: '确认清除' }));
    expect(localStorage.getItem(STORAGE_KEYS.adminKey)).toBeNull();
  });

  it('删除适配器：点击不立即删除，确认后才删除', async () => {
    const { tunerApi } = await import('@/api/clients/tuner');
    const getStats = tunerApi.getStats as ReturnType<typeof vi.fn>;
    const listAdapters = tunerApi.listAdapters as ReturnType<typeof vi.fn>;
    const deleteAdapter = tunerApi.deleteAdapter as ReturnType<typeof vi.fn>;
    // 本用例临时把 Tuner 置为在线并给出一个适配器，用例结束后还原降级态
    getStats.mockResolvedValue({
      total: 12,
      source_breakdown: {},
      positive_ratio: 0.5,
      negative_ratio: 0.5,
      anchor_count: 3,
    });
    listAdapters.mockResolvedValue([{ id: 'ad-1', name: '直播适配器' }]);
    deleteAdapter.mockClear();

    try {
      render(<SettingsPage />);
      fireEvent.click(await screen.findByRole('button', { name: '删除' }));
      expect(deleteAdapter).not.toHaveBeenCalled();
      expect(screen.getByRole('dialog')).toHaveTextContent('直播适配器');

      fireEvent.click(screen.getByRole('button', { name: '确认删除' }));
      await waitFor(() => expect(deleteAdapter).toHaveBeenCalledWith('ad-1'));
    } finally {
      getStats.mockResolvedValue(null);
      listAdapters.mockResolvedValue(null);
    }
  });

  it('设置页断开直播客户端：点击不立即调用 API，确认后才调用', async () => {
    const { healthApi } = await import('@/api/clients/health');
    const status = healthApi.getLiveClientStatus as ReturnType<typeof vi.fn>;
    const disconnect = healthApi.disconnectLiveClient as ReturnType<typeof vi.fn>;
    status.mockResolvedValue({ status: 'connected', connected: true, client_id: 'cli-9' });
    disconnect.mockClear();

    try {
      render(<SettingsPage />);
      fireEvent.click(await screen.findByRole('button', { name: '断开连接' }));
      expect(disconnect).not.toHaveBeenCalled();
      expect(screen.getByRole('dialog')).toHaveTextContent('cli-9');

      fireEvent.click(screen.getByRole('button', { name: '确认断开' }));
      await waitFor(() => expect(disconnect).toHaveBeenCalledWith('cli-9'));
    } finally {
      // 还原默认桩，避免影响后续用例的「未连接」断言
      status.mockResolvedValue({ status: 'disconnected', connected: false });
    }
  });

  it('插件区块展示空态提示', async () => {
    render(<SettingsPage />);
    expect(screen.getByText('暂无已连接的插件')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: '扫描局域网' })).toBeInTheDocument();
    expect(screen.getByRole('button', { name: '连接插件' })).toBeInTheDocument();
  });

  it('切换头像类型即时写入 settingsStore 并显示对应参数区', () => {
    render(<SettingsPage />);
    fireEvent.click(screen.getByRole('button', { name: 'Live2D' }));
    expect(useSettingsStore.getState().avatarType).toBe('live2d');
    expect(useSettingsStore.getState().live2d.enabled).toBe(true);
    expect(screen.getByText('Live2D 参数')).toBeInTheDocument();

    fireEvent.click(screen.getByRole('button', { name: 'VRM 3D' }));
    expect(useSettingsStore.getState().avatarType).toBe('vrm');
    expect(useSettingsStore.getState().vrm.enabled).toBe(true);
    expect(useSettingsStore.getState().live2d.enabled).toBe(false);
    expect(screen.getByText('VRM 参数')).toBeInTheDocument();
  });

  it('音频控件读写 audioStore', () => {
    render(<SettingsPage />);
    fireEvent.click(screen.getByRole('switch', { name: '麦克风上行' }));
    expect(useAudioStore.getState().micEnabled).toBe(true);

    fireEvent.change(screen.getByRole('slider', { name: 'TTS 音量' }), {
      target: { value: '0.5' },
    });
    expect(useAudioStore.getState().ttsVolume).toBe(0.5);

    fireEvent.change(screen.getByRole('slider', { name: '麦克风增益' }), {
      target: { value: '1.5' },
    });
    expect(useAudioStore.getState().micGain).toBe(1.5);

    fireEvent.click(screen.getByRole('switch', { name: '弹幕语音播报' }));
    expect(useAudioStore.getState().danmakuVoiceEnabled).toBe(true);
  });

  it('视觉采集：主动视觉总开关默认关，切换后写入 captureStore', () => {
    render(<SettingsPage />);
    // 总开关默认关闭
    expect(useCaptureStore.getState().visionEnabled).toBe(false);
    expect(screen.getByText(/总开关/)).toBeInTheDocument();

    const master = screen.getAllByRole('button', { name: '开启' })[0]; // 主动视觉总开关
    fireEvent.click(master);
    expect(useCaptureStore.getState().visionEnabled).toBe(true);
  });

  it('视觉采集开关仅写 captureStore 会话态并展示 petNote 提示', () => {
    render(<SettingsPage />);
    expect(
      screen.getByText(/实际采集由桌宠窗执行/),
    ).toBeInTheDocument();

    const turnOnButtons = screen.getAllByRole('button', { name: '开启' });
    expect(turnOnButtons).toHaveLength(5); // 主动视觉总开关 + 视频模式 + 帧筛选 + 屏幕共享 + 摄像头
    fireEvent.click(turnOnButtons[3]); // 屏幕共享
    expect(useCaptureStore.getState().screenActive).toBe(true);
    expect(useCaptureStore.getState().cameraActive).toBe(false);

    // 帧节奏：默认定时抽帧，切手动后间隔滑块隐藏
    fireEvent.click(screen.getByRole('button', { name: '手动点发' }));
    expect(useCaptureStore.getState().frameMode).toBe('manual');
    expect(screen.queryByRole('slider', { name: '抽帧间隔（秒）' })).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: '定时抽帧' }));
    fireEvent.change(screen.getByRole('slider', { name: '抽帧间隔（秒）' }), {
      target: { value: '10' },
    });
    expect(useCaptureStore.getState().frameIntervalSec).toBe(10);
  });

  it('视频模式开关：开启写入 store 并 best-effort 同步后端，关闭不回写', async () => {
    const { configApi } = await import('@/api/clients/config');
    // 清空其它用例（如 LLM/向量保存）对 updateConfig 的调用，隔离断言
    (configApi.updateConfig as ReturnType<typeof vi.fn>).mockClear();

    render(<SettingsPage />);
    expect(useCaptureStore.getState().videoModeEnabled).toBe(false);
    // 视觉采集区块现含 5 个采集开关（主动视觉总开关 + 视频模式 + 帧筛选 + 屏幕共享 + 摄像头）
    const turnOnButtons = screen.getAllByRole('button', { name: '开启' });
    expect(turnOnButtons).toHaveLength(5);

    // 开启视频模式：index 1（0=主动视觉总开关，1=视频模式，2=帧筛选，3=屏幕共享，4=摄像头）
    fireEvent.click(turnOnButtons[1]);
    expect(useCaptureStore.getState().videoModeEnabled).toBe(true);
    // 开启时触发后端写入 vision_enhanced.enabled=true
    await waitFor(() =>
      expect(configApi.updateConfig).toHaveBeenCalledWith('vision_enhanced', { enabled: true }),
    );

    // 关闭视频模式：单向同步，不回写 false
    (configApi.updateConfig as ReturnType<typeof vi.fn>).mockClear();
    fireEvent.click(screen.getByRole('button', { name: '关闭' }));
    expect(useCaptureStore.getState().videoModeEnabled).toBe(false);
    expect(configApi.updateConfig).not.toHaveBeenCalledWith('vision_enhanced', {
      enabled: false,
    });
  });

  it('帧筛选开关：开启写入 store 并 best-effort 同步后端，关闭不回写（Task 5）', async () => {
    const { configApi } = await import('@/api/clients/config');
    // 清空其它用例（如 LLM/向量保存）对 updateConfig 的调用，隔离断言
    (configApi.updateConfig as ReturnType<typeof vi.fn>).mockClear();

    render(<SettingsPage />);
    expect(useCaptureStore.getState().frameFilterEnabled).toBe(false);
    const turnOnButtons = screen.getAllByRole('button', { name: '开启' });

    // 开启帧筛选：index 2（0=主动视觉总开关，1=视频模式，2=帧筛选，3=屏幕共享，4=摄像头）
    fireEvent.click(turnOnButtons[2]);
    expect(useCaptureStore.getState().frameFilterEnabled).toBe(true);
    // 开启时触发后端写入 vision_enhanced.frame_filter_enabled=true（单向同步先例）
    await waitFor(() =>
      expect(configApi.updateConfig).toHaveBeenCalledWith('vision_enhanced', {
        frame_filter_enabled: true,
      }),
    );

    // 关闭帧筛选：对齐 videoMode 先例，单向同步不回写 false
    // （其余开关均为关闭态，页面此时仅帧筛选呈现「关闭」按钮）
    (configApi.updateConfig as ReturnType<typeof vi.fn>).mockClear();
    fireEvent.click(screen.getByRole('button', { name: '关闭' }));
    expect(useCaptureStore.getState().frameFilterEnabled).toBe(false);
    expect(configApi.updateConfig).not.toHaveBeenCalledWith('vision_enhanced', {
      frame_filter_enabled: false,
    });
  });

  it('i18n：settings.capture.videoMode / videoModeDesc 键在中英文 locale 均存在且非原始 key 形态', () => {
    const keys = [
      'settings.capture.videoMode',
      'settings.capture.videoModeDesc',
      'settings.capture.frameFilter',
      'settings.capture.frameFilterDesc',
      'settings.capture.dutyCycle',
      'settings.capture.dutyCycleDesc',
      'pet.capture.faceLabelsHint',
    ];
    for (const lng of ['zh-CN', 'en-US']) {
      for (const key of keys) {
        const value = i18n.t(key, { lng });
        expect(value).toBeTruthy();
        // 键缺失时 i18next 回退显示原始 key，此断言可防 D1 复现
        expect(value.startsWith('settings.capture.')).toBe(false);
      }
    }
  });

  it('帧节奏：自适应档展示，interval/adaptive 显示滑块、manual 隐藏', () => {
    render(<SettingsPage />);
    // 新增自适应档位
    expect(screen.getByRole('button', { name: '自适应' })).toBeInTheDocument();

    // 默认 interval：滑块显示
    expect(screen.getByRole('slider', { name: '抽帧间隔（秒）' })).toBeInTheDocument();

    // 切 adaptive：滑块仍显示（作为自适应基准）
    fireEvent.click(screen.getByRole('button', { name: '自适应' }));
    expect(useCaptureStore.getState().frameMode).toBe('adaptive');
    expect(screen.getByRole('slider', { name: '抽帧间隔（秒）' })).toBeInTheDocument();

    // 切 manual：滑块隐藏
    fireEvent.click(screen.getByRole('button', { name: '手动点发' }));
    expect(useCaptureStore.getState().frameMode).toBe('manual');
    expect(screen.queryByRole('slider', { name: '抽帧间隔（秒）' })).not.toBeInTheDocument();
  });

  it('自适应占空比滑条：仅 adaptive 档渲染、范围 10-90 步进 1、改动写入 store', () => {
    render(<SettingsPage />);
    // 默认 interval 档：占空比滑条不渲染（抽帧间隔滑条不受影响）
    expect(screen.queryByRole('slider', { name: '自适应占空比' })).not.toBeInTheDocument();
    expect(screen.getByRole('slider', { name: '抽帧间隔（秒）' })).toBeInTheDocument();

    // 切 adaptive：占空比滑条出现，范围 10-90、步进 1
    fireEvent.click(screen.getByRole('button', { name: '自适应' }));
    expect(useCaptureStore.getState().frameMode).toBe('adaptive');
    const duty = screen.getByRole('slider', { name: '自适应占空比' });
    expect(duty).toBeInTheDocument();
    expect(duty).toHaveAttribute('min', '10');
    expect(duty).toHaveAttribute('max', '90');
    expect(duty).toHaveAttribute('step', '1');

    // 拖动至 80：改动即写入 store
    fireEvent.change(duty, { target: { value: '80' } });
    expect(useCaptureStore.getState().frameDutyCycle).toBe(80);

    // 切回 interval：占空比滑条消失
    fireEvent.click(screen.getByRole('button', { name: '定时抽帧' }));
    expect(useCaptureStore.getState().frameMode).toBe('interval');
    expect(screen.queryByRole('slider', { name: '自适应占空比' })).not.toBeInTheDocument();
  });

  it('后端地址保存：探测通过后写入 localStorage 并提示生效', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn().mockResolvedValue(new Response('{"status":"ok"}', { status: 200 })),
    );
    render(<SettingsPage />);
    const input = screen.getByRole('textbox', { name: '后端地址' });
    fireEvent.change(input, { target: { value: 'http://192.168.1.100:8100' } });
    fireEvent.click(screen.getByRole('button', { name: '保存并测试连接' }));
    expect(await screen.findByText('已保存，连接正常')).toBeInTheDocument();
    expect(localStorage.getItem(STORAGE_KEYS.backendUrl)).toBe('http://192.168.1.100:8100');
  });

  it('前端启动设置：浏览器模式下显示不可用且不调用 Electron API', async () => {
    delete (window as { electronAPI?: unknown }).electronAPI;
    render(<SettingsPage />);
    expect(screen.getByRole('heading', { name: '前端启动设置' })).toBeInTheDocument();
    expect(screen.getByText(/浏览器模式不可用/)).toBeInTheDocument();

    // 浏览器模式点击开关不触发任何 Electron IPC
    const switchBtn = screen.getByRole('switch', { name: '前端自启动' });
    fireEvent.click(switchBtn);
    expect((window as { electronAPI?: unknown }).electronAPI).toBeUndefined();
  });

  it('前端启动设置：桌面模式下读取并更新自启动/管理员权限开关', async () => {
    const electronApi = {
      getStartupSettings: vi
        .fn()
        .mockResolvedValue({ supported: true, autoStart: false, runAsAdmin: false, isAdmin: true }),
      setAutoStart: vi
        .fn()
        .mockResolvedValue({ supported: true, autoStart: true, runAsAdmin: false, isAdmin: true }),
      setRunAsAdmin: vi
        .fn()
        .mockResolvedValue({ supported: true, autoStart: false, runAsAdmin: true, isAdmin: false }),
    };
    Object.defineProperty(window, 'electronAPI', { value: electronApi, configurable: true });
    render(<SettingsPage />);

    // 读取当前状态
    await waitFor(() => expect(electronApi.getStartupSettings).toHaveBeenCalled());

    // 切换自启动
    const autoSwitch = screen.getByRole('switch', { name: '前端自启动' });
    expect(autoSwitch).toHaveAttribute('aria-checked', 'false');
    fireEvent.click(autoSwitch);
    await waitFor(() => expect(electronApi.setAutoStart).toHaveBeenCalledWith(true));

    // 切换管理员权限：返回未提权 → 提示重启生效
    const adminSwitch = screen.getByRole('switch', { name: '管理员权限启动' });
    fireEvent.click(adminSwitch);
    await waitFor(() => expect(electronApi.setRunAsAdmin).toHaveBeenCalledWith(true));
    expect(await screen.findByText(/重启应用后以管理员权限运行/)).toBeInTheDocument();

    delete (window as { electronAPI?: unknown }).electronAPI;
  });
});
