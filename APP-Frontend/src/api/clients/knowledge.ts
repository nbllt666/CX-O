/**
 * knowledge 域客户端：独立知识库的上传 / 条目 / 检索 / 文档 / 健康检查。
 *
 * 端点面对齐后端 `/api/knowledge/*`（10 个端点）。鉴权头（x-api-key）由
 * `@/api/base` 的请求拦截器统一注入，本文件不重复处理。
 * 错误直接透传：`request` 已把 axios 异常归一化为 Error，由调用方展示。
 */
import type { AxiosProgressEvent } from 'axios';
import { request } from '../base';

// ========== 冻结类型 ==========

export interface KnowledgeItem {
  item_id: string;
  agent_id: string;
  item_type: 'doc_chunk' | 'experience';
  title?: string;
  content: string;
  tags: string[];
  importance: number;
  document_id?: string | null;
  created_at: string;
}

export interface KnowledgeDocument {
  document_id: string;
  agent_id: string;
  filename: string;
  mime: string;
  size_bytes: number;
  parse_status: 'pending' | 'parsing' | 'parsed' | 'failed' | 'unsupported';
  parse_error?: string | null;
  created_at: string;
  /** 文档详情端点附加字段：文本预览 */
  text_preview?: string | null;
  /** 文档详情端点附加字段：分块数 */
  chunk_count?: number;
}

export interface KnowledgeSearchHit extends KnowledgeItem {
  score: number;
}

export interface KnowledgeHealth {
  enabled: boolean;
  vector_enabled: boolean;
  fts_enabled: boolean;
  asr_provider?: string | null;
  ffmpeg_available: boolean;
}

// ========== 内部工具 ==========

/** 构造 agent_id 查询参数；未指定时不发送该键 */
function agentParams(agentId?: string): { params: { agent_id?: string } } {
  return { params: agentId ? { agent_id: agentId } : {} };
}

// ========== API 方法 ==========

export const knowledgeApi = {
  /** 上传文档（multipart/form-data）；后台解析，返回文档摘要 */
  uploadDocument(
    formData: FormData,
    onProgress?: (percent: number) => void,
  ): Promise<{
    document_id: string;
    parse_status: KnowledgeDocument['parse_status'];
    deduplicated: boolean;
  }> {
    return request<{
      document_id: string;
      parse_status: KnowledgeDocument['parse_status'];
      deduplicated: boolean;
    }>({
      url: '/api/knowledge/upload',
      method: 'post',
      data: formData,
      // 默认 JSON 头会破坏 multipart 解析，这里显式覆盖；axios 会补全 boundary
      headers: { 'Content-Type': 'multipart/form-data' },
      onUploadProgress: onProgress
        ? (event: AxiosProgressEvent) => {
            const total = event.total ?? 0;
            onProgress(total > 0 ? Math.round((event.loaded / total) * 100) : 0);
          }
        : undefined,
    });
  },

  /** 写入经验条目（item_type=experience） */
  createEntry(body: {
    agent_id?: string;
    title?: string;
    content: string;
    tags?: string[];
    importance?: number;
  }): Promise<KnowledgeItem & { deduplicated?: boolean }> {
    return request<KnowledgeItem & { deduplicated?: boolean }>({
      url: '/api/knowledge/entries',
      method: 'post',
      data: body,
    });
  },

  /** 条目列表（支持类型 / 标签 / 关键词 / 分页过滤） */
  listItems(params: {
    agent_id?: string;
    item_type?: string;
    tags?: string;
    q?: string;
    limit?: number;
    offset?: number;
  }): Promise<{ items: KnowledgeItem[]; total: number }> {
    return request<{ items: KnowledgeItem[]; total: number }>({
      url: '/api/knowledge/items',
      params,
    });
  },

  /** 条目详情 */
  getItem(itemId: string, agentId?: string): Promise<KnowledgeItem> {
    return request<KnowledgeItem>({
      url: `/api/knowledge/items/${encodeURIComponent(itemId)}`,
      ...agentParams(agentId),
    });
  },

  /** 软删除条目（同时删除其向量） */
  deleteItem(itemId: string, agentId?: string): Promise<{ success: boolean }> {
    return request<{ success: boolean }>({
      url: `/api/knowledge/items/${encodeURIComponent(itemId)}`,
      method: 'delete',
      ...agentParams(agentId),
    });
  },

  /** 混合检索（向量 + FTS，服务端降级并返回 fallback 标记） */
  search(body: {
    agent_id?: string;
    query: string;
    top_k?: number;
    tags?: string[];
    item_type?: string;
  }): Promise<{ hits: KnowledgeSearchHit[]; total?: number; fallback?: boolean }> {
    return request<{ hits: KnowledgeSearchHit[]; total?: number; fallback?: boolean }>({
      url: '/api/knowledge/search',
      method: 'post',
      data: body,
    });
  },

  /** 文档列表与解析状态 */
  listDocuments(params?: {
    agent_id?: string;
    limit?: number;
    offset?: number;
  }): Promise<{ documents: KnowledgeDocument[]; total: number }> {
    return request<{ documents: KnowledgeDocument[]; total: number }>({
      url: '/api/knowledge/documents',
      params: params ?? {},
    });
  },

  /** 文档详情：解析状态 + 文本预览 + 分块数 */
  getDocument(documentId: string, agentId?: string): Promise<KnowledgeDocument> {
    return request<KnowledgeDocument>({
      url: `/api/knowledge/documents/${encodeURIComponent(documentId)}`,
      ...agentParams(agentId),
    });
  },

  /** 删除文档（级联删分块 + 向量 + 物理文件） */
  deleteDocument(documentId: string, agentId?: string): Promise<{ success: boolean }> {
    return request<{ success: boolean }>({
      url: `/api/knowledge/documents/${encodeURIComponent(documentId)}`,
      method: 'delete',
      ...agentParams(agentId),
    });
  },

  /** 知识库健康状态 */
  getHealth(agentId?: string): Promise<KnowledgeHealth> {
    return request<KnowledgeHealth>({
      url: '/api/knowledge/health',
      ...agentParams(agentId),
    });
  },
};
