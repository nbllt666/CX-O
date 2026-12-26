import { describe, it, expect, beforeAll, beforeEach, afterEach, vi } from 'vitest';
import { render, screen, cleanup, act } from '@testing-library/react';
import LiveOverlayPage from './LiveOverlayPage';
import i18n from '../../i18n';
import type { LiveDanmakuData } from '@/hooks/useLiveWebSocket';

/**
 * LiveOverlayPage 冒烟 + 关键交互测试（SubTask 8.2，管理窗预览形态）：
 * useLiveWebSocket 打桩（捕获 onDanmaku / onStreamContent）；
 * PetAvatar 打桩（避免加载 Live2D 运行时）。
 */
const liveWs = vi.hoisted(() => ({
  isConnected: true,
  onDanmaku: undefined as ((d: LiveDanmakuData) => void) | undefined,
  onStreamContent: undefined as ((c: string) => void) | undefined,
  options: undefined as Record<string, unknown> | undefined,
}));

// B1-4：捕获 PetAvatar 入参（校验口型 ref 已注入）
const avatarProps = vi.hoisted(() => ({
  current: undefined as
    | { volumeRef?: { current: number }; vowelWeightsRef?: { current: unknown } }
    | undefined,
}));

vi.mock('@/hooks/useLiveWebSocket', () => ({
  useLiveWebSocket: (options: {
    onDanmaku?: (d: LiveDanmakuData) => void;
    onStreamContent?: (c: string) => void;
  }) => {
    liveWs.onDanmaku = options.onDanmaku;
    liveWs.onStreamContent = options.onStreamContent;
    liveWs.options = options as Record<string, unknown>;
    return {
      isConnected: liveWs.isConnected,
      connectionCount: 1,
      sendMessage: vi.fn(),
      sendAudio: vi.fn(),
      disconnect: vi.fn(),
      reconnect: vi.fn(),
    };
  },
}));

vi.mock('@/components/pet/PetAvatar', async () => {
  const React = await import('react');
  return {
    // B1-4：捕获口型 ref 入参（形象源/分屏页必须注入 volumeRef / vowelWeightsRef）
    PetAvatar: React.forwardRef(function PetAvatarMock(
      props: { volumeRef?: { current: number }; vowelWeightsRef?: { current: unknown } },
      _ref: unknown,
    ) {
      avatarProps.current = props;
      return <div data-testid="pet-avatar" />;
    }),
  };
});

describe('LiveOverlayPage 直播分屏页（管理窗预览）', () => {
  beforeAll(async () => {
    await i18n.changeLanguage('zh-CN');
  });

  beforeEach(() => {
    // 让 SubtitleDisplay 打字机逐字在一次回调内完成（jsdom 无可靠 rAF）
    let fakeNow = performance.now();
    vi.stubGlobal('requestAnimationFrame', (cb: FrameRequestCallback) => {
      fakeNow += 100_000;
      cb(fakeNow);
      return 0;
    });
    vi.stubGlobal('cancelAnimationFrame', () => {});
  });

  afterEach(() => {
    cleanup();
    vi.clearAllMocks();
    vi.unstubAllGlobals();
    liveWs.isConnected = true;
    liveWs.onDanmaku = undefined;
    liveWs.onStreamContent = undefined;
    liveWs.options = undefined;
    avatarProps.current = undefined;
  });

  it('渲染头像区/弹幕区/音频区/字幕分屏布局与控制条', () => {
    render(<LiveOverlayPage />);

    // 管理窗预览形态：显示顶部控制条与分区标注
    expect(screen.getByText('直播分屏')).toBeInTheDocument();
    expect(screen.getByText('预览背景')).toBeInTheDocument();
    expect(screen.getByText('头像区')).toBeInTheDocument();
    expect(screen.getByText('弹幕区')).toBeInTheDocument();
    expect(screen.getByText('音频状态')).toBeInTheDocument();
    expect(screen.getByTestId('pet-avatar')).toBeInTheDocument();
  });

  it('背景切换按钮在「预览/透明」间切换', () => {
    render(<LiveOverlayPage />);

    const toggle = screen.getByText('预览背景');
    act(() => toggle.click());
    expect(screen.getByText('透明背景')).toBeInTheDocument();
  });

  it('头像区注入口型 ref 并订阅播报时间线（B1-4）', () => {
    render(<LiveOverlayPage />);

    expect(avatarProps.current?.volumeRef).toBeDefined();
    expect(avatarProps.current?.vowelWeightsRef).toBeDefined();
    expect(avatarProps.current?.volumeRef?.current).toBe(0);
    expect(liveWs.options?.onTTSSync).toBeTypeOf('function');
    expect(liveWs.options?.onTTSTick).toBeTypeOf('function');
    expect(liveWs.options?.onTTSEnd).toBeTypeOf('function');
    expect(liveWs.options?.onDisconnect).toBeTypeOf('function');
  });

  it('弹幕与字幕事件驱动渲染', () => {
    render(<LiveOverlayPage />);

    act(() => {
      liveWs.onDanmaku?.({ id: 'd1', content: '分屏弹幕' });
    });
    expect(screen.getByText('分屏弹幕')).toBeInTheDocument();

    act(() => {
      liveWs.onStreamContent?.('分屏字幕内容');
    });
    // 字幕打字机完成
    expect(screen.getByText('分屏字幕内容')).toBeInTheDocument();
  });

  it('首帧骨架 → 首帧后退场；字幕空态在无回复时可见（H5）', () => {
    render(<LiveOverlayPage />);

    // 首帧未到：弹幕区以骨架占位，字幕区给出可见空态提示
    expect(document.querySelectorAll('.animate-pulse').length).toBeGreaterThan(0);
    expect(screen.getByText(/暂无回复/, { selector: 'span' })).toBeInTheDocument();

    // 首帧到达：骨架退场，字幕空态消失
    act(() => {
      liveWs.onStreamContent?.('首帧字幕');
    });
    expect(document.querySelectorAll('.animate-pulse')).toHaveLength(0);
    expect(screen.queryByText(/暂无回复/, { selector: 'span' })).not.toBeInTheDocument();
  });

  it('未连接时弹幕区展示空态而非骨架（无连接/无回复）', () => {
    liveWs.isConnected = false;
    render(<LiveOverlayPage />);

    expect(screen.getAllByText('暂无弹幕').length).toBeGreaterThan(0);
    expect(screen.getByText('未连接')).toBeInTheDocument();
    expect(document.querySelectorAll('.animate-pulse')).toHaveLength(0);
  });
});
