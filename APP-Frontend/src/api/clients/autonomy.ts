/**
 * autonomy 域客户端：CX-O-Autonomy「Agent 生活」自主系统访问层。
 * 端点面对齐后端 server/api/routers/autonomy.py（挂载前缀 /api）：
 *   GET  /api/autonomy/status
 *   POST /api/autonomy/control
 *   GET  /api/autonomy/audit
 *   GET  /api/autonomy/config
 *   PUT  /api/autonomy/config
 *
 * T13a 动机/情绪界面与隐私端点（server/api/routers/motivation.py，同 /api 前缀）：
 *   GET  /api/autonomy/affect/status      动机/情绪状态投影（旧四维 + needs + episode + 生效）
 *   GET  /api/autonomy/affect/settings    模式与四开关
 *   PUT  /api/autonomy/affect/settings    局部更新
 *   GET  /api/autonomy/affect/timeline    intent/A10/ack 时间线（分页）
 *   POST /api/autonomy/affect/reset       立即归零
 *   POST /api/autonomy/affect/calibration 手动 needs 调整
 *   POST /api/autonomy/affect/feedback    合适/过强/不适
 *   GET  /api/autonomy/privacy/consents   8 类授权
 *   PUT  /api/autonomy/privacy/consents   改写单项授权
 *   POST /api/autonomy/privacy/deletions  创建删除（T15 真实实现，返回两仓聚合回执）
 *   GET  /api/autonomy/privacy/deletions/{id}  删除进度（deletionReceipt 全字段）
 *
 * 降级口径（对齐 tuner.ts）：
 * - 查询类（getStatus/getConfig/getAudit 及 affect 查询）失败返回 null / 空页，供 UI 降级展示；
 *   其中 getStatus 对「未启用」不抛错（后端返回 {"status": "disabled"}，HTTP 200）。
 * - 触发/变更类（control/updateConfig 及 affect 变更）抛归一化错误（normalizeError）。
 */
import { request, normalizeError } from '../base';
import type {
  AffectCalibrationResult,
  AffectFeedbackResult,
  AffectResetResult,
  AffectSettings,
  AffectStatus,
  AffectTimelinePage,
  AutonomyAuditEntry,
  AutonomyConfig,
  AutonomyControlResult,
  AutonomyStatus,
  PrivacyConsents,
} from '../types';

/** 控制指令枚举（对齐后端 CONTROL_ACTIONS，共 4 项） */
export type AutonomyControlAction = 'enable' | 'disable' | 'pause' | 'resume';

/** 审计日志分页响应：{"items": [...], "total": int} */
export interface AutonomyAuditPage {
  items: AutonomyAuditEntry[];
  total: number;
}

// ── T13b 删除与跨仓回执（对齐 contracts/design/t13_ui_privacy.md §5.2/§5.3、
//    server/api/routers/motivation.py A10/A11 与 affect/deletion.py 的 aggregate 视图） ──

/** 删除作用域（与 deletionTombstonePayload.scope / DELETION_SCOPES 同词表） */
export type DeletionScope = 'agent' | 'session' | 'episode' | 'export';

/** 删除回执五态（只有 deleted 允许"已删除"，design §5.3） */
export type DeletionStatus =
  | 'accepted'
  | 'propagating'
  | 'deleted'
  | 'failed'
  | 'pending_retry';

/** motivation_v2.schema.json#/definitions/deletionReceipt 的线路形态 */
export interface DeletionReceipt {
  deletion_id: string;
  status: DeletionStatus;
  cxo_delete_ok: boolean;
  cx_s_delete_ok: boolean;
  cxo_deleted: number;
  cx_s_deleted: number;
  failures: string[];
  all_old_refs_unreadable: boolean;
  next_retry_at: string | null;
  deletion_epoch: number;
}

/**
 * A10/A11 响应：`DeletionCoordinator.aggregate()` 投影。
 * `cxo` / `cx_s` 为两仓计数与各自 success 标记；`slo` 为实测耗时（`met=null` 表示当前不可判定）。
 */
export interface DeletionAggregate {
  deletion_id: string;
  status: DeletionStatus;
  deletion_epoch: number;
  all_old_refs_unreadable: boolean;
  failures: string[];
  next_retry_at: string | null;
  cxo: { delete_ok: boolean; deleted: number };
  cx_s: { delete_ok: boolean; deleted: number; status?: string | null; failures?: string[] };
  slo?: { target_s?: number; elapsed_s?: number | null; met?: boolean | null } | null;
  receipt?: DeletionReceipt | null;
  slo_target_s?: number;
}

/** A10 请求体（`scope=session/episode` 必须同时给 agent_id 与 target_id） */
export interface DeletionCreateBody {
  scope: DeletionScope;
  target_id: string;
  agent_id?: string;
  include_history?: boolean;
  trace_id?: string;
  request_ids?: string[];
  refs?: string[];
}

export const autonomyApi = {
  /**
   * 状态快照。未启用返回 {status: "disabled"}（HTTP 200）；后端离线/网络失败返回 null，
   * 供 UI 展示错误态。
   */
  async getStatus(): Promise<AutonomyStatus | null> {
    try {
      return await request<AutonomyStatus>({ url: '/api/autonomy/status' });
    } catch {
      return null;
    }
  },

  /** 下发控制指令（enable/disable/pause/resume）；失败抛归一化错误 */
  async control(action: AutonomyControlAction): Promise<AutonomyControlResult> {
    try {
      return await request<AutonomyControlResult>({
        url: '/api/autonomy/control',
        method: 'post',
        data: { action },
      });
    } catch (err) {
      throw normalizeError(err);
    }
  },

  /** 审计日志分页；后端离线返回 null（供 UI 降级为错误提示） */
  async getAudit(params?: { limit?: number; offset?: number }): Promise<AutonomyAuditPage | null> {
    try {
      return await request<AutonomyAuditPage>({
        url: '/api/autonomy/audit',
        params: { limit: params?.limit ?? 20, offset: params?.offset ?? 0 },
      });
    } catch {
      return null;
    }
  },

  /** 当前配置；未装配（404）/后端离线返回 null */
  async getConfig(): Promise<AutonomyConfig | null> {
    try {
      return await request<AutonomyConfig>({ url: '/api/autonomy/config' });
    } catch {
      return null;
    }
  },

  /** 局部更新配置并保存（非法字段后端返回 422）；失败抛归一化错误 */
  async updateConfig(partial: Partial<AutonomyConfig>): Promise<AutonomyConfig> {
    try {
      return await request<AutonomyConfig>({
        url: '/api/autonomy/config',
        method: 'put',
        data: partial,
      });
    } catch (err) {
      throw normalizeError(err);
    }
  },

  // ── T13a 状态与证据 ──

  /** 动机/情绪状态投影；后端离线返回 null（供 UI 分区降级，不影响既有 5 块） */
  async getAffectStatus(): Promise<AffectStatus | null> {
    try {
      return await request<AffectStatus>({ url: '/api/autonomy/affect/status' });
    } catch {
      return null;
    }
  },

  /** 模式与四开关；读失败返回 null（UI 必须显示"无法读取当前设置"，不得显示默认开启） */
  async getAffectSettings(): Promise<AffectSettings | null> {
    try {
      return await request<AffectSettings>({ url: '/api/autonomy/affect/settings' });
    } catch {
      return null;
    }
  },

  /** 局部更新模式/开关；失败抛归一化错误（UI 回滚到服务端旧值） */
  async updateAffectSettings(partial: Partial<AffectSettings>): Promise<AffectSettings> {
    try {
      return await request<AffectSettings>({
        url: '/api/autonomy/affect/settings',
        method: 'put',
        data: partial,
      });
    } catch (err) {
      throw normalizeError(err);
    }
  },

  /** intent/A10/ack 时间线分页；失败返回 null（局部错误 + 重试） */
  async getAffectTimeline(params?: {
    limit?: number;
    offset?: number;
  }): Promise<AffectTimelinePage | null> {
    try {
      return await request<AffectTimelinePage>({
        url: '/api/autonomy/affect/timeline',
        params: { limit: params?.limit ?? 20, offset: params?.offset ?? 0 },
      });
    } catch {
      return null;
    }
  },

  /** 立即归零（只撤销控制面，不承诺当轮撤销已发出的 steer）；失败抛归一化错误 */
  async resetAffect(reason?: string): Promise<AffectResetResult> {
    try {
      return await request<AffectResetResult>({
        url: '/api/autonomy/affect/reset',
        method: 'post',
        data: { reason: reason ?? null },
      });
    } catch (err) {
      throw normalizeError(err);
    }
  },

  /** 手动 needs 调整（冷却/上限/确认由后端裁决；失败抛归一化错误，不回显为已生效） */
  async submitCalibration(body: {
    need_id: string;
    value?: number;
    delta?: number;
    reason?: string;
    confirmed_by_human?: boolean;
  }): Promise<AffectCalibrationResult> {
    try {
      return await request<AffectCalibrationResult>({
        url: '/api/autonomy/affect/calibration',
        method: 'post',
        data: body,
      });
    } catch (err) {
      throw normalizeError(err);
    }
  },

  /** 反馈三档（无 active intent 时后端 409）；失败抛归一化错误 */
  async submitFeedback(body: {
    rating: 'appropriate' | 'too_strong' | 'uncomfortable';
    intent_id: string;
    intent_version: number;
    reason?: string;
  }): Promise<AffectFeedbackResult> {
    try {
      return await request<AffectFeedbackResult>({
        url: '/api/autonomy/affect/feedback',
        method: 'post',
        data: body,
      });
    } catch (err) {
      throw normalizeError(err);
    }
  },

  // ── T13a 隐私与授权 ──

  /** 8 类授权；读失败返回 null（UI 必须全部显示"未知"，不得显示已开/已关） */
  async getConsents(): Promise<PrivacyConsents | null> {
    try {
      return await request<PrivacyConsents>({ url: '/api/autonomy/privacy/consents' });
    } catch {
      return null;
    }
  },

  /** 改写单项授权（撤回即停止新采集）；失败抛归一化错误 */
  async updateConsent(body: {
    consent_key: string;
    granted: boolean;
  }): Promise<PrivacyConsents['items'][number]> {
    try {
      return await request<PrivacyConsents['items'][number]>({
        url: '/api/autonomy/privacy/consents',
        method: 'put',
        data: body,
      });
    } catch (err) {
      throw normalizeError(err);
    }
  },

  // ── T13b 删除与跨仓回执 ──

  /**
   * 创建删除并立即执行一次（A10）。响应是**两仓聚合后的真实回执**——
   * `status=deleted` 只在两仓都删净且旧 ref 不可读时出现。
   * 501/超时/4xx 一律抛归一化错误，调用方必须进错误态，不得视为成功。
   */
  async createDeletion(body: DeletionCreateBody): Promise<DeletionAggregate> {
    try {
      return await request<DeletionAggregate>({
        url: '/api/autonomy/privacy/deletions',
        method: 'post',
        data: body,
      });
    } catch (err) {
      throw normalizeError(err);
    }
  },

  /** 读取删除进度（A11）；未知 id（404）/离线/超时返回 null（UI 保留上次回执 + 错误态） */
  async getDeletion(deletionId: string): Promise<DeletionAggregate | null> {
    try {
      return await request<DeletionAggregate>({
        url: `/api/autonomy/privacy/deletions/${encodeURIComponent(deletionId)}`,
      });
    } catch {
      return null;
    }
  },
};
