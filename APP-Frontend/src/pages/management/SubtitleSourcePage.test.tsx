import { describe, it, expect, beforeAll, beforeEach, afterEach, vi } from 'vitest';
import { render, screen, cleanup, act } from '@testing-library/react';
import SubtitleSourcePage from './SubtitleSourcePage';
import i18n from '../../i18n';

/**
 * SubtitleSourcePage 冒烟 + 事件驱动测试（SubTask 8.2，OBS 字幕源）：
 * useLiveWebSocket 打桩捕获 onStreamContent，校验字幕流链路复用、占位态，
 * 以及增量分片累加 / 终稿校准 / 新一轮重置（后端只推 delta，不是累计全文）。
 */
type StreamHandler = (c: string, meta?: { final: boolean }) => void;

const liveWs = vi.hoisted(() => ({
  onStreamContent: undefined as StreamHandler | undefined,
}));

vi.mock('@/hooks/useLiveWebSocket', () => ({
  useLiveWebSocket: (options: { onStreamContent?: StreamHandler }) => {
    liveWs.onStreamContent = options.onStreamContent;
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

describe('SubtitleSourcePage 字幕源页', () => {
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
    liveWs.onStreamContent = undefined;
  });

  it('无字幕时渲染占位提示与 OBS 提示', () => {
    render(<SubtitleSourcePage />);
    expect(screen.getByText(/等待 AI 回复字幕/)).toBeInTheDocument();
    expect(screen.getByText(/字幕源 · OBS 浏览器源/)).toBeInTheDocument();
  });

  it('AI 回复流驱动字幕显示', () => {
    render(<SubtitleSourcePage />);

    act(() => {
      liveWs.onStreamContent?.('这是一段 AI 回复字幕');
    });
    // 打字机完成：完整字幕可见；占位提示消失
    expect(screen.queryByText(/等待 AI 回复字幕/)).not.toBeInTheDocument();
    expect(screen.getByText('这是一段 AI 回复字幕')).toBeInTheDocument();
  });

  it('同轮多个增量分片累加为完整文本（不覆盖、不只剩最后一片）', () => {
    render(<SubtitleSourcePage />);

    act(() => {
      liveWs.onStreamContent?.('你好，', { final: false });
    });
    act(() => {
      liveWs.onStreamContent?.('世界', { final: false });
    });

    expect(screen.getByText('你好，世界')).toBeInTheDocument();
    // 最后一个分片不能单独出现（旧实现按分片替换会只剩「世界」）
    expect(screen.queryByText('世界')).not.toBeInTheDocument();
  });

  it('上一轮终稿后再来分片时重置，不拼接上一轮文本', () => {
    render(<SubtitleSourcePage />);

    act(() => {
      liveWs.onStreamContent?.('上一轮', { final: false });
    });
    // response 终稿：以全文校准累计结果，并标记本轮结束
    act(() => {
      liveWs.onStreamContent?.('上一轮完成', { final: true });
    });
    expect(screen.getByText('上一轮完成')).toBeInTheDocument();

    // 新一轮首片：上一轮已结束 → 先重置再累加
    act(() => {
      liveWs.onStreamContent?.('新一轮', { final: false });
    });
    expect(screen.getByText('新一轮')).toBeInTheDocument();
    expect(screen.queryByText(/上一轮完成新一轮/)).not.toBeInTheDocument();
  });
});
