/**
 * knowledgeApi 请求形状测试（Task 11）。
 *
 * `@/api/base` 的 request 整体打桩，逐个方法验证：
 * - URL / method / data / params / headers 是否按后端端点约定发送
 * - item_id / document_id 是否做 URL 编码
 * - agent_id 仅在显式传入时出现在查询参数中
 * - 上传进度回调的 0-100 百分比换算（total 缺失回退 0）
 * - request 抛出的 Error 原样透传（不吞异常）
 */
import { describe, it, expect, vi, afterEach } from 'vitest';

import { knowledgeApi } from './knowledge';
import { request } from '../base';

vi.mock('../base', () => ({ request: vi.fn() }));

/** request 调用配置快照（仅声明本测试关心的字段） */
interface CapturedConfig {
  url: string;
  method?: string;
  data?: unknown;
  params?: Record<string, unknown>;
  headers?: Record<string, string>;
  onUploadProgress?: (event: { loaded: number; total?: number }) => void;
}

const requestMock = request as unknown as ReturnType<typeof vi.fn>;

function configAt(index: number): CapturedConfig {
  return requestMock.mock.calls[index][0] as CapturedConfig;
}

afterEach(() => {
  vi.clearAllMocks();
});

describe('knowledgeApi 请求形状', () => {
  it('uploadDocument 以 multipart POST 提交 FormData，并把进度换算为 0-100', async () => {
    requestMock.mockResolvedValue({
      document_id: 'doc-1',
      parse_status: 'pending',
      deduplicated: false,
    });
    const formData = new FormData();
    formData.append('agent_id', 'default');
    const onProgress = vi.fn();

    await knowledgeApi.uploadDocument(formData, onProgress);

    const config = configAt(0);
    expect(config.url).toBe('/api/knowledge/upload');
    expect(config.method).toBe('post');
    expect(config.data).toBe(formData);
    expect(config.headers).toEqual({ 'Content-Type': 'multipart/form-data' });
    expect(config.onUploadProgress).toBeTypeOf('function');

    config.onUploadProgress?.({ loaded: 25, total: 100 });
    expect(onProgress).toHaveBeenLastCalledWith(25);

    // 四舍五入到整数百分比
    config.onUploadProgress?.({ loaded: 1, total: 3 });
    expect(onProgress).toHaveBeenLastCalledWith(33);

    // total 缺失时回退 0，避免 NaN
    config.onUploadProgress?.({ loaded: 7 });
    expect(onProgress).toHaveBeenLastCalledWith(0);
  });

  it('uploadDocument 未传进度回调时不挂载 onUploadProgress', async () => {
    requestMock.mockResolvedValue({ document_id: 'doc-2', parse_status: 'parsed', deduplicated: true });

    await knowledgeApi.uploadDocument(new FormData());

    expect(configAt(0).onUploadProgress).toBeUndefined();
  });

  it('createEntry POST 到 /api/knowledge/entries 且请求体原样透传', async () => {
    requestMock.mockResolvedValue({});
    const body = {
      agent_id: 'default',
      title: '经验标题',
      content: '经验正文',
      tags: ['项目资料'],
      importance: 4,
    };

    await knowledgeApi.createEntry(body);

    const config = configAt(0);
    expect(config.url).toBe('/api/knowledge/entries');
    expect(config.method).toBe('post');
    expect(config.data).toBe(body);
  });

  it('listItems 为 GET /api/knowledge/items，过滤参数走 params', async () => {
    requestMock.mockResolvedValue({ items: [], total: 0 });
    const params = {
      agent_id: 'default',
      item_type: 'experience',
      tags: '资料',
      q: '关键词',
      limit: 50,
      offset: 10,
    };

    await knowledgeApi.listItems(params);

    const config = configAt(0);
    expect(config.url).toBe('/api/knowledge/items');
    expect(config.method).toBeUndefined();
    expect(config.params).toBe(params);
  });

  it('listDocuments 为 GET /api/knowledge/documents，未传参时 params 为空对象', async () => {
    requestMock.mockResolvedValue({ documents: [], total: 0 });

    await knowledgeApi.listDocuments({ agent_id: 'default', limit: 100 });
    expect(configAt(0).url).toBe('/api/knowledge/documents');
    expect(configAt(0).params).toEqual({ agent_id: 'default', limit: 100 });

    await knowledgeApi.listDocuments();
    expect(configAt(1).params).toEqual({});
  });

  it('getItem / deleteItem 对 item_id 编码，agent_id 仅传入时出现', async () => {
    requestMock.mockResolvedValue({});

    await knowledgeApi.getItem('a/b c');
    expect(configAt(0).url).toBe('/api/knowledge/items/a%2Fb%20c');
    expect(configAt(0).method).toBeUndefined();
    expect(configAt(0).params).toEqual({});

    await knowledgeApi.getItem('a/b c', 'agent-2');
    expect(configAt(1).params).toEqual({ agent_id: 'agent-2' });

    await knowledgeApi.deleteItem('x y', 'agent-2');
    expect(configAt(2).url).toBe('/api/knowledge/items/x%20y');
    expect(configAt(2).method).toBe('delete');
    expect(configAt(2).params).toEqual({ agent_id: 'agent-2' });

    await knowledgeApi.deleteItem('x y');
    expect(configAt(3).params).toEqual({});
  });

  it('search POST 到 /api/knowledge/search 且检索条件原样透传', async () => {
    requestMock.mockResolvedValue({ hits: [], total: 0, fallback: true });
    const body = {
      agent_id: 'default',
      query: '向量检索不可用怎么办',
      top_k: 50,
      tags: ['资料'],
      item_type: 'doc_chunk',
    };

    await knowledgeApi.search(body);

    const config = configAt(0);
    expect(config.url).toBe('/api/knowledge/search');
    expect(config.method).toBe('post');
    expect(config.data).toBe(body);
  });

  it('getDocument / deleteDocument 对 document_id 编码，agent_id 仅传入时出现', async () => {
    requestMock.mockResolvedValue({});

    await knowledgeApi.getDocument('docs/报告 1.pdf');
    expect(configAt(0).url).toBe('/api/knowledge/documents/docs%2F%E6%8A%A5%E5%91%8A%201.pdf');
    expect(configAt(0).params).toEqual({});

    await knowledgeApi.getDocument('docs/报告 1.pdf', 'agent-2');
    expect(configAt(1).params).toEqual({ agent_id: 'agent-2' });

    await knowledgeApi.deleteDocument('doc-1', 'default');
    expect(configAt(2).url).toBe('/api/knowledge/documents/doc-1');
    expect(configAt(2).method).toBe('delete');
    expect(configAt(2).params).toEqual({ agent_id: 'default' });
  });

  it('getHealth 为 GET /api/knowledge/health，agent_id 可选', async () => {
    requestMock.mockResolvedValue({
      enabled: true,
      vector_enabled: true,
      fts_enabled: true,
      ffmpeg_available: true,
    });

    await knowledgeApi.getHealth();
    expect(configAt(0).url).toBe('/api/knowledge/health');
    expect(configAt(0).method).toBeUndefined();
    expect(configAt(0).params).toEqual({});

    await knowledgeApi.getHealth('agent-2');
    expect(configAt(1).params).toEqual({ agent_id: 'agent-2' });
  });

  it('request 抛出的 Error 原样透传，10 个方法均不吞异常', async () => {
    const error = new Error('后端不可达');
    const calls: Array<() => Promise<unknown>> = [
      () => knowledgeApi.uploadDocument(new FormData()),
      () => knowledgeApi.createEntry({ content: '内容' }),
      () => knowledgeApi.listItems({}),
      () => knowledgeApi.getItem('item-1'),
      () => knowledgeApi.deleteItem('item-1'),
      () => knowledgeApi.search({ query: '关键词' }),
      () => knowledgeApi.listDocuments(),
      () => knowledgeApi.getDocument('doc-1'),
      () => knowledgeApi.deleteDocument('doc-1'),
      () => knowledgeApi.getHealth(),
    ];

    for (const call of calls) {
      requestMock.mockRejectedValueOnce(error);
      await expect(call()).rejects.toBe(error);
    }

    expect(requestMock).toHaveBeenCalledTimes(calls.length);
  });
});
