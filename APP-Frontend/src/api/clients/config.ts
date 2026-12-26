/**
 * config 域客户端：后端配置读取/更新与各子系统配置查询。
 * 端点面对齐 CX-O-Frontend clients/config.ts。
 */
import { clearApiCache, request } from '../base';
import type {
  FirewallBlockEntry,
  FirewallBlockPayload,
  FirewallRejectedPage,
  FirewallStats,
  FrontendLimits,
} from '../types';

export const DEFAULT_LIMITS: FrontendLimits = {
  max_upload_size_mb: 500,
  max_chat_images: 20,
  avatar_min_width: 100,
  avatar_max_width: 1200,
  temperature_max: 5,
  speed_max: 3,
};

export const configApi = {
  getConfig(): Promise<Record<string, unknown>> {
    return request<Record<string, unknown>>({ url: '/api/config' });
  },

  /** 获取前端限制参数；失败时回退默认值（与现有前端口径一致） */
  async getLimits(): Promise<FrontendLimits> {
    try {
      return await request<FrontendLimits>({ url: '/api/config/limits' });
    } catch {
      return { ...DEFAULT_LIMITS };
    }
  },

  async updateConfig(section: string, data: Record<string, unknown>): Promise<void> {
    await request({ url: '/api/config', method: 'put', data: { section, data } });
    clearApiCache();
  },

  getDanmakuConfig(): Promise<Record<string, unknown>> {
    return request<Record<string, unknown>>({ url: '/api/danmaku/config' });
  },

  getFirewallConfig(): Promise<Record<string, unknown>> {
    return request<Record<string, unknown>>({ url: '/api/firewall/config' });
  },

  getFirewallV3Config(): Promise<Record<string, unknown>> {
    return request<Record<string, unknown>>({ url: '/api/firewall/v3/config' });
  },

  getVadConfig(): Promise<Record<string, unknown>> {
    return request<Record<string, unknown>>({ url: '/api/vad/config' });
  },

  getSenseVoiceStreamingConfig(): Promise<Record<string, unknown>> {
    return request<Record<string, unknown>>({ url: '/api/config/sensevoice-streaming' });
  },

  getGraphConfig(): Promise<Record<string, unknown>> {
    return request<Record<string, unknown>>({ url: '/api/graph/config' });
  },

  // ── 弹幕防火墙运营端点（Task 6，对齐 server/api/routers/firewall.py） ──

  /** 统计快照；后端缺字段时以 0 补齐，调用方无需再做空值兜底 */
  async getFirewallStats(): Promise<FirewallStats> {
    const res = await request<{ status?: string; stats?: Partial<FirewallStats> }>({
      url: '/api/firewall/stats',
    });
    return { ...EMPTY_FIREWALL_STATS, ...(res?.stats ?? {}) };
  },

  /** 黑名单列表（已过期项由服务侧惰性清理） */
  async listFirewallBlocks(): Promise<FirewallBlockEntry[]> {
    const res = await request<{ status?: string; items?: FirewallBlockEntry[] }>({
      url: '/api/firewall/blocklist',
    });
    return Array.isArray(res?.items) ? res.items : [];
  },

  /** 新增/覆盖封禁；返回后端回显条目 */
  async addFirewallBlock(payload: FirewallBlockPayload): Promise<FirewallBlockEntry> {
    const res = await request<{ status?: string; item?: FirewallBlockEntry }>({
      url: '/api/firewall/blocklist',
      method: 'post',
      data: payload,
    });
    return (
      res?.item ?? {
        user_id: payload.user_id,
        reason: payload.reason ?? '',
        expires_at: null,
        created_at: Date.now() / 1000,
      }
    );
  },

  /** 解除封禁；不存在时后端返回 404（由 request 归一化为 Error 抛出） */
  async removeFirewallBlock(userId: string): Promise<void> {
    await request({
      url: `/api/firewall/blocklist/${encodeURIComponent(userId)}`,
      method: 'delete',
    });
  },

  /** 处置留痕分页（按时间倒序；空库返回空列表而非报错） */
  async getFirewallRejected(
    params: { limit?: number; offset?: number } = {},
  ): Promise<FirewallRejectedPage> {
    const res = await request<{
      status?: string;
      items?: FirewallRejectedPage['items'];
      total?: number;
    }>({ url: '/api/firewall/rejected', params });
    const items = Array.isArray(res?.items) ? res.items : [];
    return { items, total: typeof res?.total === 'number' ? res.total : items.length };
  },
};

/** 统计骨架默认值：后端未返回的计数按 0 展示，避免页面出现 undefined */
const EMPTY_FIREWALL_STATS: FirewallStats = {
  allowed: 0,
  blocked: 0,
  suspect: 0,
  llm_timeout: 0,
  injection_detected: 0,
  blocklist_size: 0,
};
