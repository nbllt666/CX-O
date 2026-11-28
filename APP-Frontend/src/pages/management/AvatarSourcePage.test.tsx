import { describe, it, expect, beforeAll, afterEach, vi } from 'vitest';
import { render, screen, cleanup } from '@testing-library/react';
import AvatarSourcePage from './AvatarSourcePage';
import i18n from '../../i18n';

/**
 * AvatarSourcePage 冒烟测试（SubTask 8.2，OBS 头像源）：
 * 复用 Task 3 头像系统，PetAvatar 打桩，校验自包含渲染与 OBS 提示。
 * B1-4：页面新增 /ws/live 连接（口型数据源），useLiveWebSocket 打桩避免真实建连。
 */
const liveWs = vi.hoisted(() => ({
  options: undefined as
    | {
        onTTSSync?: (d: unknown) => void;
        onTTSTick?: (d: unknown) => void;
        onTTSEnd?: () => void;
        onDisconnect?: () => void;
      }
    | undefined,
}));

vi.mock('@/hooks/useLiveWebSocket', () => ({
  useLiveWebSocket: (options: Record<string, unknown>) => {
    liveWs.options = options;
    return {
      isConnected: true,
      connectionCount: 1,
      sendMessage: vi.fn(),
      sendAudio: vi.fn(),
      disconnect: vi.fn(),
      reconnect: vi.fn(),
    };
  },
}));

// PetAvatar 打桩：捕获口型 ref 入参（B1-4 口型数据源必须注入）
const avatarProps = vi.hoisted(() => ({
  current: undefined as
    | { volumeRef?: { current: number }; vowelWeightsRef?: { current: unknown } }
    | undefined,
}));

vi.mock('@/components/pet/PetAvatar', () => ({
  PetAvatar: (props: { volumeRef?: { current: number }; vowelWeightsRef?: { current: unknown } }) => {
    avatarProps.current = props;
    return <div data-testid="pet-avatar" />;
  },
}));

describe('AvatarSourcePage 头像源页', () => {
  beforeAll(async () => {
    await i18n.changeLanguage('zh-CN');
  });

  afterEach(() => {
    cleanup();
    vi.clearAllMocks();
    liveWs.options = undefined;
    avatarProps.current = undefined;
  });

  it('自包含渲染头像实例与 OBS 提示', () => {
    render(<AvatarSourcePage />);
    expect(screen.getByTestId('pet-avatar')).toBeInTheDocument();
    expect(screen.getByText(/头像源 · OBS 浏览器源/)).toBeInTheDocument();
    expect(screen.getByText(/1920×1080/)).toBeInTheDocument();
  });

  it('向 PetAvatar 注入口型 ref，并订阅 Live WS 播报时间线', () => {
    render(<AvatarSourcePage />);
    expect(avatarProps.current?.volumeRef).toBeDefined();
    expect(avatarProps.current?.vowelWeightsRef).toBeDefined();
    expect(avatarProps.current?.volumeRef?.current).toBe(0);
    expect(liveWs.options?.onTTSSync).toBeTypeOf('function');
    expect(liveWs.options?.onTTSTick).toBeTypeOf('function');
    expect(liveWs.options?.onTTSEnd).toBeTypeOf('function');
    expect(liveWs.options?.onDisconnect).toBeTypeOf('function');
  });
});
