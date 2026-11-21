/**
 * KnowledgePage 关键交互测试（Task 11）。
 *
 * agents / knowledge 两个域客户端整体打桩，覆盖：
 * - 初始加载（agent 下拉 + 文档列表 + 条目列表）
 * - 空态文案
 * - 关键词检索（防抖后调用 search，展示 fallback 提示）
 * - 切换 agent 后按新 agent_id 重新拉取
 * - 上传文件（FormData 含 agent_id，成功后刷新文档/条目）
 * - 删除文档（window.confirm 确认后调用 deleteDocument）
 * - 文档列表加载失败的错误态（不崩溃）
 * - pending 文档存在时每 3 秒静默轮询（全部终态停止）
 */
import { describe, it, expect, beforeAll, beforeEach, afterEach, vi } from 'vitest';
import { render, screen, fireEvent, cleanup, waitFor } from '@testing-library/react';

import KnowledgePage from './KnowledgePage';
import i18n from '../../i18n';
import { agentsApi } from '@/api/clients/agents';
import { knowledgeApi } from '@/api/clients/knowledge';
import type { KnowledgeDocument, KnowledgeItem } from '@/api/clients/knowledge';

vi.mock('@/api/clients/agents', () => ({
  agentsApi: {
    getAgents: vi.fn(),
  },
}));

vi.mock('@/api/clients/knowledge', () => ({
  knowledgeApi: {
    uploadDocument: vi.fn(),
    createEntry: vi.fn(),
    listItems: vi.fn(),
    getItem: vi.fn(),
    deleteItem: vi.fn(),
    search: vi.fn(),
    listDocuments: vi.fn(),
    getDocument: vi.fn(),
    deleteDocument: vi.fn(),
    getHealth: vi.fn(),
  },
}));

const mockedAgents = vi.mocked(agentsApi);
const mockedKnowledge = vi.mocked(knowledgeApi);

const SAMPLE_AGENTS = [
  { id: 'default', name: '默认' },
  { id: 'agent-2', name: '助理' },
];

const SAMPLE_DOCUMENTS: KnowledgeDocument[] = [
  {
    document_id: 'doc-1',
    agent_id: 'default',
    filename: '说明书.pdf',
    mime: 'application/pdf',
    size_bytes: 2048,
    parse_status: 'parsed',
    created_at: '2026-11-01T10:00:00Z',
    text_preview: '文档预览内容',
    chunk_count: 5,
  },
];

const SAMPLE_ITEMS: KnowledgeItem[] = [
  {
    item_id: 'item-1',
    agent_id: 'default',
    item_type: 'doc_chunk',
    title: '条目一号',
    content: '这是知识条目的正文内容，用于测试渲染。',
    tags: ['资料', '测试'],
    importance: 4,
    document_id: 'doc-1',
    created_at: '2026-11-01T10:00:00Z',
  },
];

const SEARCH_PLACEHOLDER = '输入关键词，内容命中走混合检索；留空则显示条目列表';

describe('KnowledgePage 知识库页', () => {
  beforeAll(async () => {
    await i18n.changeLanguage('zh-CN');
  });

  beforeEach(() => {
    mockedAgents.getAgents.mockResolvedValue(SAMPLE_AGENTS);
    mockedKnowledge.listDocuments.mockResolvedValue({
      documents: SAMPLE_DOCUMENTS,
      total: SAMPLE_DOCUMENTS.length,
    });
    mockedKnowledge.listItems.mockResolvedValue({
      items: SAMPLE_ITEMS,
      total: SAMPLE_ITEMS.length,
    });
    mockedKnowledge.search.mockResolvedValue({ hits: [], total: 0, fallback: false });
  });

  afterEach(() => {
    cleanup();
    vi.clearAllMocks();
  });

  it('初始加载渲染 agent 下拉、文档名与条目内容', async () => {
    render(<KnowledgePage />);

    expect(await screen.findByText('说明书.pdf')).toBeInTheDocument();
    expect(await screen.findByText('条目一号')).toBeInTheDocument();
    expect(screen.getByText('这是知识条目的正文内容，用于测试渲染。')).toBeInTheDocument();

    // agent 列表：default 用默认文案，其余 agent 进入下拉
    expect(screen.getByLabelText('Agent')).toHaveValue('default');
    expect(await screen.findByRole('option', { name: '助理' })).toBeInTheDocument();

    expect(mockedKnowledge.listDocuments).toHaveBeenCalledWith({
      agent_id: 'default',
      limit: 100,
    });
    expect(mockedKnowledge.listItems).toHaveBeenCalledWith(
      expect.objectContaining({ agent_id: 'default', limit: 50 }),
    );
  });

  it('文档与条目均为空时展示空态文案', async () => {
    mockedKnowledge.listDocuments.mockResolvedValue({ documents: [], total: 0 });
    mockedKnowledge.listItems.mockResolvedValue({ items: [], total: 0 });

    render(<KnowledgePage />);

    expect(
      await screen.findByText('还没有上传任何文档，可从上方选择文件上传。'),
    ).toBeInTheDocument();
    expect(
      await screen.findByText('暂无知识条目，上传文档解析完成后将自动分块入库。'),
    ).toBeInTheDocument();
  });

  it('输入关键词防抖后调用 search，并在服务端降级时展示 fallback 提示', async () => {
    mockedKnowledge.search.mockResolvedValue({
      hits: SAMPLE_ITEMS.map((item) => ({ ...item, score: 0.875 })),
      total: 1,
      fallback: true,
    });

    render(<KnowledgePage />);
    await screen.findByText('说明书.pdf');

    fireEvent.change(screen.getByPlaceholderText(SEARCH_PLACEHOLDER), {
      target: { value: '向量检索' },
    });

    await waitFor(() => {
      expect(mockedKnowledge.search).toHaveBeenCalledWith(
        expect.objectContaining({
          agent_id: 'default',
          query: '向量检索',
          top_k: 50,
        }),
      );
    });

    expect(
      await screen.findByText('向量检索不可用，已降级为关键词检索。'),
    ).toBeInTheDocument();
    expect(await screen.findByText('检索结果')).toBeInTheDocument();
    // 命中结果附带匹配度
    expect(screen.getByText('匹配度 0.875')).toBeInTheDocument();
  });

  it('切换 agent 后按新的 agent_id 重新拉取列表', async () => {
    render(<KnowledgePage />);
    await screen.findByText('说明书.pdf');

    fireEvent.change(screen.getByLabelText('Agent'), { target: { value: 'agent-2' } });

    expect(screen.getByLabelText('Agent')).toHaveValue('agent-2');
    await waitFor(() => {
      expect(mockedKnowledge.listDocuments).toHaveBeenLastCalledWith({
        agent_id: 'agent-2',
        limit: 100,
      });
    });
    await waitFor(() => {
      expect(mockedKnowledge.listItems).toHaveBeenLastCalledWith(
        expect.objectContaining({ agent_id: 'agent-2' }),
      );
    });
  });

  it('选择文件并上传：FormData 携带 agent_id，成功后刷新文档与条目', async () => {
    mockedKnowledge.uploadDocument.mockResolvedValue({
      document_id: 'doc-new',
      parse_status: 'pending',
      deduplicated: false,
    });

    render(<KnowledgePage />);
    await screen.findByText('说明书.pdf');
    expect(mockedKnowledge.listDocuments).toHaveBeenCalledTimes(1);

    const file = new File(['hello knowledge'], 'notes.txt', { type: 'text/plain' });
    fireEvent.change(screen.getByTestId('knowledge-file-input'), {
      target: { files: [file] },
    });
    expect(screen.getByText(/已选择 1 个文件/)).toBeInTheDocument();

    fireEvent.click(screen.getByRole('button', { name: '开始上传' }));

    await waitFor(() => {
      expect(mockedKnowledge.uploadDocument).toHaveBeenCalledTimes(1);
    });
    const [formData] = mockedKnowledge.uploadDocument.mock.calls[0];
    expect(formData).toBeInstanceOf(FormData);
    expect(formData.get('agent_id')).toBe('default');
    expect(formData.get('file')).toBe(file);

    expect(await screen.findByText('已上传 1 个文件，正在后台解析。')).toBeInTheDocument();
    await waitFor(() => {
      expect(mockedKnowledge.listDocuments).toHaveBeenCalledTimes(2);
    });
  });

  it('删除文档需确认，确认后调用 deleteDocument 并刷新列表', async () => {
    const confirmSpy = vi.spyOn(window, 'confirm').mockReturnValue(true);

    render(<KnowledgePage />);
    await screen.findByText('说明书.pdf');

    fireEvent.click(screen.getByTestId('delete-document-doc-1'));

    await waitFor(() => {
      expect(confirmSpy).toHaveBeenCalled();
      expect(mockedKnowledge.deleteDocument).toHaveBeenCalledWith('doc-1', 'default');
    });
    await waitFor(() => {
      expect(mockedKnowledge.listDocuments).toHaveBeenCalledTimes(2);
    });

    confirmSpy.mockRestore();
  });

  it('文档列表加载失败时展示可见错误文案且页面不崩溃', async () => {
    mockedKnowledge.listDocuments.mockRejectedValueOnce(new Error('后端连接失败'));

    render(<KnowledgePage />);

    expect(await screen.findByText('后端连接失败')).toBeInTheDocument();
    expect(screen.getByRole('alert')).toHaveTextContent('后端连接失败');
    // 页面其余区域仍正常渲染
    expect(screen.getByText('上传文档')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: '重试' })).toBeInTheDocument();
  });

  it('存在待解析文档时每 3 秒静默刷新文档列表', async () => {
    mockedKnowledge.listDocuments.mockResolvedValue({
      documents: [{ ...SAMPLE_DOCUMENTS[0], parse_status: 'pending' }],
      total: 1,
    });

    render(<KnowledgePage />);
    await screen.findByText('说明书.pdf');
    expect(mockedKnowledge.listDocuments).toHaveBeenCalledTimes(1);

    await waitFor(
      () => {
        expect(mockedKnowledge.listDocuments).toHaveBeenCalledTimes(2);
      },
      { timeout: 5000 },
    );
    // 轮询为静默刷新，不触发加载态（列表持续可见）
    expect(screen.getByText('说明书.pdf')).toBeInTheDocument();
  }, 10000);
});
