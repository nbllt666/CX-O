/**
 * 弹幕流纯逻辑层（无 React 依赖，可单测）。
 *
 * 状态机：
 * - append：弹幕直接入渲染队列（上限 MAX_ITEMS，先进先出截断）
 * - buffer：暂停滚动时弹幕进缓存队列（上限 MAX_PENDING），不触发渲染滚动
 * - flush：恢复滚动时把缓存并入渲染队列尾部
 * - remove：按 id 撤回单条（服务端 danmaku_removed），渲染队列与缓存队列同时清理
 * - clear：清屏，渲染队列与缓存队列同时清空
 */

/** 列表行类型：普通弹幕（缺省）/ 礼物提示 / 进入提示 */
export type DanmakuItemKind = 'gift' | 'enter';

export interface DanmakuItem {
  id: string;
  /** 昵称；空串由展示层兜底为 i18n 匿名文案 */
  username: string;
  content: string;
  /** 弹幕颜色（WS 下发，可选）；缺省时展示层用主题 accent 色 */
  color?: string;
  /** 服务端风险分 0-100（可选）；达阈值时展示层加轻微警示色 */
  risk?: number;
  /** 非普通弹幕的提示行类型（gift/enter）；缺省即普通弹幕 */
  kind?: DanmakuItemKind;
  /** 接收时间戳（ms epoch） */
  ts: number;
}

export interface DanmakuFeedState {
  /** 已入列、参与渲染的弹幕 */
  items: DanmakuItem[];
  /** 暂停期缓存的弹幕（恢复后并入 items） */
  pending: DanmakuItem[];
}

export type DanmakuFeedAction =
  | { type: 'append'; item: DanmakuItem }
  | { type: 'buffer'; item: DanmakuItem }
  | { type: 'flush' }
  | { type: 'remove'; id: string }
  | { type: 'clear' };

/** 渲染队列上限：超出丢弃最旧，控制透明窗体重绘成本 */
export const MAX_ITEMS = 200;
/** 缓存队列上限：长时间暂停时防内存膨胀 */
export const MAX_PENDING = 500;

export const initialDanmakuFeedState: DanmakuFeedState = { items: [], pending: [] };

export function danmakuFeedReducer(
  state: DanmakuFeedState,
  action: DanmakuFeedAction,
): DanmakuFeedState {
  switch (action.type) {
    case 'append':
      return { ...state, items: [...state.items, action.item].slice(-MAX_ITEMS) };
    case 'buffer':
      return { ...state, pending: [...state.pending, action.item].slice(-MAX_PENDING) };
    case 'flush':
      if (state.pending.length === 0) return state;
      return {
        items: [...state.items, ...state.pending].slice(-MAX_ITEMS),
        pending: [],
      };
    case 'remove': {
      // 撤回：两个队列同时按 id 清理；目标不存在时原样返回同一引用，
      // 便于调用方/测试断言「未知 id 的撤回是幂等空操作」。
      const inItems = state.items.some((i) => i.id === action.id);
      const inPending = state.pending.some((i) => i.id === action.id);
      if (!inItems && !inPending) return state;
      return {
        items: inItems ? state.items.filter((i) => i.id !== action.id) : state.items,
        pending: inPending ? state.pending.filter((i) => i.id !== action.id) : state.pending,
      };
    }
    case 'clear':
      return initialDanmakuFeedState;
  }
}

/** WS 弹幕数据的最小入参形状（与 useLiveWebSocket 的 LiveDanmakuData 兼容） */
export interface RawDanmakuData {
  id?: string;
  /** 服务端稳定消息 id（撤回引用用），优先级高于 id */
  msg_id?: string;
  content?: string;
  username?: string;
  color?: string;
  /** 服务端风险分 0-100 */
  risk?: number;
}

/**
 * 将 WS 下发的原始弹幕规整为 DanmakuItem。
 * - content 去空白；空内容（含纯空白）返回 null，调用方丢弃
 * - id 优先级：服务端 msg_id > 旧字段 id > 本地兜底 `dm-{now}-{seq}`
 *   （seq 由调用方单调递增，防同毫秒碰撞；旧帧不带 msg_id 仍可渲染）
 * - username 仅做 trim，空串留给展示层按 i18n 兜底
 * - risk 仅接受有限数值，缺省/非法归一为 undefined
 */
export function toDanmakuItem(
  data: RawDanmakuData,
  now: number,
  seq: number,
): DanmakuItem | null {
  const content = (data.content ?? '').trim();
  if (!content) return null;
  const risk =
    typeof data.risk === 'number' && Number.isFinite(data.risk) ? data.risk : undefined;
  return {
    id: data.msg_id || data.id || `dm-${now}-${seq}`,
    username: (data.username ?? '').trim(),
    content,
    color: data.color || undefined,
    risk,
    ts: now,
  };
}
