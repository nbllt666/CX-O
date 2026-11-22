/**
 * dream 域客户端：DreamTalk 双 LLM 梦境对话访问层。
 * 端点面对齐后端 server/api/routers/dreamtalk.py（挂载前缀 /api）：
 *   GET  /api/dreamtalk/health
 *   POST /api/dreamtalk/sessions
 *   GET  /api/dreamtalk/sessions
 *   GET  /api/dreamtalk/sessions/{id}
 *   POST /api/dreamtalk/sessions/{id}/message
 *   POST /api/dreamtalk/sessions/{id}/wake
 *   GET  /api/dreamtalk/sessions/{id}/recall
 *   GET  /api/dreamtalk/recall
 *   GET  /api/dreamtalk/config
 *   PUT  /api/dreamtalk/config
 *
 * 降级口径（对齐 physio.ts / autonomy.ts）：
 * - 查询类（getHealth/listSessions/getSession/getRecall/listRecalls/getConfig）
 *   失败返回 null，供 UI 降级展示。
 * - 变更类（startSession/sendMessage/wake/updateConfig）抛归一化错误
 *   （normalizeError），供 UI 捕获提示。
 * - 写端点所需的 x-api-key 由 base.ts 拦截器按既有 auth 配置统一注入。
 */
import { request, normalizeError } from '../base';
import type {
  DreamTalkConfig,
  DreamTalkMode,
  DreamTalkRecall,
  DreamTalkSession,
  DreamTalkSessionView,
  DreamTalkStatus,
} from '../types';

/** 会话列表 / 摘要列表的后端响应包装 */
interface DreamTalkSessionListResult {
  items: DreamTalkSession[];
}

interface DreamTalkRecallListResult {
  items: DreamTalkRecall[];
}

export const dreamApi = {
  /**
   * DreamTalk 服务健康快照。后端离线 / 网络失败返回 null，供 UI 展示错误态；
   * 服务未启用时仍返回 HTTP 200（enabled=false）。
   */
  async getHealth(): Promise<DreamTalkStatus | null> {
    try {
      return await request<DreamTalkStatus>({ url: '/api/dreamtalk/health' });
    } catch {
      return null;
    }
  },

  /** 入睡：按模式创建会话并推进首轮；失败抛归一化错误 */
  async startSession(mode: DreamTalkMode, agentId = 'default'): Promise<DreamTalkSessionView> {
    try {
      return await request<DreamTalkSessionView>({
        url: '/api/dreamtalk/sessions',
        method: 'post',
        params: { agent_id: agentId },
        data: { mode },
      });
    } catch (err) {
      throw normalizeError(err);
    }
  },

  /** 最近会话列表（不含回合）；后端离线返回 null */
  async listSessions(agentId = 'default'): Promise<DreamTalkSession[] | null> {
    try {
      const result = await request<DreamTalkSessionListResult>({
        url: '/api/dreamtalk/sessions',
        params: { agent_id: agentId },
      });
      return result.items ?? [];
    } catch {
      return null;
    }
  },

  /** 梦境档案（会话 + 回合 + 可选醒后摘要）；后端离线返回 null */
  async getSession(sessionId: string, agentId = 'default'): Promise<DreamTalkSessionView | null> {
    try {
      return await request<DreamTalkSessionView>({
        url: `/api/dreamtalk/sessions/${encodeURIComponent(sessionId)}`,
        params: { agent_id: agentId },
      });
    } catch {
      return null;
    }
  },

  /** 醒者插话并推进一轮；空内容等价「继续做梦」；失败抛归一化错误 */
  async sendMessage(
    sessionId: string,
    content: string,
    agentId = 'default',
  ): Promise<DreamTalkSessionView> {
    try {
      return await request<DreamTalkSessionView>({
        url: `/api/dreamtalk/sessions/${encodeURIComponent(sessionId)}/message`,
        method: 'post',
        params: { agent_id: agentId },
        data: { content },
      });
    } catch (err) {
      throw normalizeError(err);
    }
  },

  /** 醒来：结束会话并生成 DreamRecall；失败抛归一化错误 */
  async wake(sessionId: string, agentId = 'default'): Promise<DreamTalkSessionView> {
    try {
      return await request<DreamTalkSessionView>({
        url: `/api/dreamtalk/sessions/${encodeURIComponent(sessionId)}/wake`,
        method: 'post',
        params: { agent_id: agentId },
      });
    } catch (err) {
      throw normalizeError(err);
    }
  },

  /** 单场梦的清醒侧摘要（不含回合）；后端离线返回 null */
  async getRecall(sessionId: string, agentId = 'default'): Promise<DreamTalkRecall | null> {
    try {
      return await request<DreamTalkRecall>({
        url: `/api/dreamtalk/sessions/${encodeURIComponent(sessionId)}/recall`,
        params: { agent_id: agentId },
      });
    } catch {
      return null;
    }
  },

  /** 全部醒来摘要（不含回合）；后端离线返回 null */
  async listRecalls(agentId = 'default'): Promise<DreamTalkRecall[] | null> {
    try {
      const result = await request<DreamTalkRecallListResult>({
        url: '/api/dreamtalk/recall',
        params: { agent_id: agentId },
      });
      return result.items ?? [];
    } catch {
      return null;
    }
  },

  /** 当前 DreamTalk 配置（独立配置节，未启用也可读）；后端离线返回 null */
  async getConfig(): Promise<DreamTalkConfig | null> {
    try {
      return await request<DreamTalkConfig>({ url: '/api/dreamtalk/config' });
    } catch {
      return null;
    }
  },

  /** 局部更新 DreamTalk 配置（后端深度合并 + 校验，非法字段 422）；失败抛归一化错误 */
  async updateConfig(partial: Partial<DreamTalkConfig>): Promise<DreamTalkConfig> {
    try {
      return await request<DreamTalkConfig>({
        url: '/api/dreamtalk/config',
        method: 'put',
        data: partial,
      });
    } catch (err) {
      throw normalizeError(err);
    }
  },
};
