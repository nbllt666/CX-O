/**
 * 配置热更新订阅钩子——连接后端 /ws，监听 `config_changed` 事件并广播到事件总线。
 *
 * 独立于聊天 useWebSocket：管理界面并非始终停留在 ChatPage，需要一条常驻的
 * 轻量连接来接收配置变更通知。
 *
 * 重连复用 ws/transport 的 backoff 策略（指数退避 + 抖动 + 上限，满 maxAttempts
 * 后停止自动重连），避免后端长时间不可用时每个管理窗口按固定间隔无上限重连形成
 * 重连风暴；重连耗尽后由 transport 在页面恢复可见 / 网络 online 时自动重试。
 */
import { useCallback } from 'react';
import { getWsBaseUrl, withWsAuth } from '../api/base';
import { emitConfigChanged } from '../lib/configEvents';
import { emitMeetingState, emitDanmakuReply } from '../lib/meetingEvents';
import { useWSTransport } from './ws/transport';

interface UseConfigReloadReturn {
  isConnected: boolean;
}

interface ConfigReloadFrame {
  event?: string;
  type?: string;
  room_id?: string;
  agent_id?: string;
  text?: string;
  username?: string;
  data?: { section?: string; requires_restart?: boolean };
}

export function useConfigReload(): UseConfigReloadReturn {
  const handleMessage = useCallback((event: MessageEvent) => {
    try {
      const data = JSON.parse(event.data as string) as ConfigReloadFrame;
      if (data.event === 'config_changed' && data.data?.section) {
        emitConfigChanged({
          section: data.data.section,
          requiresRestart: !!data.data.requires_restart,
        });
      }
      // meeting_state / danmaku_reply：后端经 /ws 全连接广播，复用本连接转发到事件总线
      if (data.type === 'meeting_state' && data.room_id) {
        emitMeetingState({ room_id: data.room_id, data: data.data });
      }
      if (data.type === 'danmaku_reply' && data.room_id) {
        emitDanmakuReply({
          room_id: data.room_id,
          agent_id: String(data.agent_id ?? ''),
          text: String(data.text ?? ''),
          username: String(data.username ?? ''),
        });
      }
    } catch {
      // 非 JSON 或非配置/会议事件，忽略
    }
  }, []);

  const { isConnected } = useWSTransport({
    urlBuilder: () => withWsAuth(`${getWsBaseUrl()}/ws`),
    // 指数退避 + 抖动 + 上限（1s 起、×2、30s 封顶、±30%、8 次后停止）
    reconnect: { strategy: 'backoff' },
    onMessage: handleMessage,
  });

  return { isConnected };
}

export default useConfigReload;
