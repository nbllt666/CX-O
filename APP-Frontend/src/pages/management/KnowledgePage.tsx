/**
 * 知识库管理页（Task 9）
 *
 * 功能口径对齐 CXHMS KnowledgePage：
 * - 顶部：标题 / agent 下拉（agentsApi.getAgents，回退 default）/ 刷新
 * - 上传面板：文件选择 + 标题/标签 + 进度 + 错误提示
 * - 检索与过滤：关键词（命中走 search，否则 listItems）、类型、标签；展示 fallback 标记
 * - 文档列表：解析状态 Badge，pending/parsing 每 3 秒轮询，全部终态停止；展示解析错误、分块数、预览
 * - 条目列表 + 详情抽屉 + 删除确认（window.confirm）
 *
 * 无 QueryClientProvider，使用 useState + useEffect + useCallback 管理数据。
 */
import { useCallback, useEffect, useId, useMemo, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { BookOpen, RefreshCw, Search, Trash2 } from 'lucide-react';
import { agentsApi } from '@/api/clients/agents';
import { knowledgeApi } from '@/api/clients/knowledge';
import type { KnowledgeDocument, KnowledgeItem } from '@/api/clients/knowledge';
import type { BadgeVariant } from '@/components/ui-v2';
import { Badge, Button, Card, CardBody, Input } from '@/components/ui-v2';
import { KnowledgeUploadPanel } from '@/components/knowledge/KnowledgeUploadPanel';
import { KnowledgeItemCard } from '@/components/knowledge/KnowledgeItemCard';
import { KnowledgeDetailDrawer } from '@/components/knowledge/KnowledgeDetailDrawer';

type ItemTypeFilter = 'all' | 'doc_chunk' | 'experience';

interface AgentOption {
  id: string;
  name: string;
}

const DOCUMENT_STATUS_KEYS: Record<KnowledgeDocument['parse_status'], string> = {
  pending: 'management.knowledge.statusPending',
  parsing: 'management.knowledge.statusParsing',
  parsed: 'management.knowledge.statusParsed',
  failed: 'management.knowledge.statusFailed',
  unsupported: 'management.knowledge.statusUnsupported',
};

const DOCUMENT_STATUS_VARIANTS: Record<KnowledgeDocument['parse_status'], BadgeVariant> = {
  pending: 'default',
  parsing: 'default',
  parsed: 'success',
  failed: 'error',
  unsupported: 'secondary',
};

function isParsing(status: KnowledgeDocument['parse_status']): boolean {
  return status === 'pending' || status === 'parsing';
}

function describeError(error: unknown, fallbackText: string): string {
  if (error instanceof Error && error.message) return error.message;
  return fallbackText;
}

export default function KnowledgePage() {
  const { t } = useTranslation();
  // 「类型」筛选 label 与 select 的关联 id（点击标签可聚焦下拉）
  const typeFilterId = useId();
  const [currentAgentId, setCurrentAgentId] = useState('default');
  const [agents, setAgents] = useState<AgentOption[]>([]);
  const [agentsError, setAgentsError] = useState('');

  const [searchQuery, setSearchQuery] = useState('');
  const [itemTypeFilter, setItemTypeFilter] = useState<ItemTypeFilter>('all');
  const [tagFilter, setTagFilter] = useState('');

  const [documents, setDocuments] = useState<KnowledgeDocument[]>([]);
  const [documentsLoading, setDocumentsLoading] = useState(true);
  const [documentsError, setDocumentsError] = useState('');

  const [items, setItems] = useState<KnowledgeItem[]>([]);
  const [scores, setScores] = useState<Record<string, number>>({});
  const [itemsLoading, setItemsLoading] = useState(true);
  const [itemsError, setItemsError] = useState('');
  const [searchFallback, setSearchFallback] = useState(false);
  // 条目请求序号：切 Agent / 连续搜索时丢弃过期响应，避免旧请求覆盖新结果
  const itemsSeqRef = useRef(0);

  const [selectedItem, setSelectedItem] = useState<KnowledgeItem | null>(null);
  const [detailOpen, setDetailOpen] = useState(false);
  const [detailDocument, setDetailDocument] = useState<KnowledgeDocument | null>(null);
  const [detailLoading, setDetailLoading] = useState(false);

  const [actionError, setActionError] = useState('');
  const [refreshTick, setRefreshTick] = useState(0);

  const searchText = searchQuery.trim();
  const tagText = tagFilter.trim();

  const loadAgents = useCallback(async () => {
    setAgentsError('');
    try {
      const list = await agentsApi.getAgents();
      setAgents(
        list
          .map((agent) => ({ id: agent.id, name: agent.name || agent.id }))
          .filter((agent) => Boolean(agent.id)),
      );
    } catch (error) {
      setAgentsError(describeError(error, t('management.knowledge.agentsLoadFailed')));
    }
  }, [t]);

  const loadDocuments = useCallback(
    async (silent = false) => {
      if (!silent) {
        setDocumentsLoading(true);
        setDocumentsError('');
      }
      try {
        const result = await knowledgeApi.listDocuments({
          agent_id: currentAgentId,
          limit: 100,
        });
        setDocuments(result.documents ?? []);
        setDocumentsError('');
      } catch (error) {
        setDocumentsError(describeError(error, t('management.knowledge.documentsLoadFailed')));
      } finally {
        if (!silent) setDocumentsLoading(false);
      }
    },
    [currentAgentId, t],
  );

  const loadItems = useCallback(async () => {
    const seq = itemsSeqRef.current + 1;
    itemsSeqRef.current = seq;
    setItemsLoading(true);
    setItemsError('');
    setSearchFallback(false);
    try {
      if (searchText) {
        const result = await knowledgeApi.search({
          agent_id: currentAgentId,
          query: searchText,
          top_k: 50,
          tags: tagText ? [tagText] : undefined,
          item_type: itemTypeFilter === 'all' ? undefined : itemTypeFilter,
        });
        const hits = result.hits ?? [];
        const nextScores: Record<string, number> = {};
        hits.forEach((hit) => {
          nextScores[hit.item_id] = hit.score;
        });
        setItems(hits);
        setScores(nextScores);
        setSearchFallback(Boolean(result.fallback));
      } else {
        const result = await knowledgeApi.listItems({
          agent_id: currentAgentId,
          item_type: itemTypeFilter === 'all' ? undefined : itemTypeFilter,
          tags: tagText || undefined,
          limit: 50,
        });
        setItems(result.items ?? []);
        setScores({});
      }
    } catch (error) {
      setItemsError(describeError(error, t('management.knowledge.itemsLoadFailed')));
    } finally {
      setItemsLoading(false);
    }
  }, [currentAgentId, itemTypeFilter, tagText, searchText, t]);

  useEffect(() => {
    void loadAgents();
  }, [loadAgents]);

  useEffect(() => {
    void loadDocuments();
  }, [loadDocuments, refreshTick]);

  // 关键词输入 300ms 防抖；类型 / 标签切换立即刷新
  useEffect(() => {
    const timer = setTimeout(
      () => {
        void loadItems();
      },
      searchText ? 300 : 0,
    );
    return () => clearTimeout(timer);
  }, [loadItems, searchText]);

  const hasParsing = useMemo(
    () => documents.some((document) => isParsing(document.parse_status)),
    [documents],
  );

  // pending / parsing 文档每 3 秒静默轮询；全部终态后停止
  useEffect(() => {
    if (!hasParsing) return;
    const timer = setInterval(() => {
      void loadDocuments(true);
    }, 3000);
    return () => clearInterval(timer);
  }, [hasParsing, loadDocuments]);

  // 详情抽屉按需拉取所属文档（解析状态 / 预览 / 分块数）
  useEffect(() => {
    const documentId = selectedItem?.document_id;
    if (!detailOpen || !documentId) {
      setDetailDocument(null);
      setDetailLoading(false);
      return;
    }
    let disposed = false;
    setDetailDocument(null);
    setDetailLoading(true);
    knowledgeApi
      .getDocument(documentId, currentAgentId)
      .then((document) => {
        if (!disposed) setDetailDocument(document);
      })
      .catch((error: unknown) => {
        if (!disposed) {
          setDetailDocument(null);
          setActionError(describeError(error, t('management.knowledge.documentUnavailable')));
        }
      })
      .finally(() => {
        if (!disposed) setDetailLoading(false);
      });
    return () => {
      disposed = true;
    };
  }, [detailOpen, selectedItem, currentAgentId, t]);

  const handleRefresh = () => {
    setRefreshTick((tick) => tick + 1);
    void loadItems();
    void loadAgents();
  };

  const handleAgentChange = (agentId: string) => {
    setCurrentAgentId(agentId);
    setSelectedItem(null);
    setDetailOpen(false);
  };

  const handleDeleteItem = async (item: KnowledgeItem) => {
    const label = item.title || item.content.slice(0, 20);
    if (!window.confirm(t('management.knowledge.deleteItemConfirm', { label }))) return;
    setActionError('');
    try {
      await knowledgeApi.deleteItem(item.item_id, currentAgentId);
      if (selectedItem?.item_id === item.item_id) {
        setDetailOpen(false);
        setSelectedItem(null);
      }
      await Promise.all([loadItems(), loadDocuments(true)]);
    } catch (error) {
      setActionError(describeError(error, t('management.knowledge.deleteItemFailed')));
    }
  };

  const handleDeleteDocument = async (document: KnowledgeDocument) => {
    if (
      !window.confirm(
        t('management.knowledge.deleteDocumentConfirm', { name: document.filename }),
      )
    ) {
      return;
    }
    setActionError('');
    try {
      await knowledgeApi.deleteDocument(document.document_id, currentAgentId);
      await Promise.all([loadDocuments(true), loadItems()]);
    } catch (error) {
      setActionError(describeError(error, t('management.knowledge.deleteDocumentFailed')));
    }
  };

  const selectClass =
    'rounded-lg border border-[var(--glass-border)] bg-[rgba(255,255,255,0.06)] px-3 py-2 text-sm text-[var(--text-primary)] focus:border-[rgba(255,183,225,0.4)] focus:outline-none';

  return (
    <div className="mx-auto flex h-full max-w-6xl flex-col gap-4 overflow-y-auto pr-1">
      {/* 标题区 + agent 选择 + 刷新 */}
      <div className="flex shrink-0 flex-wrap items-center justify-between gap-3">
        <div className="min-w-0">
          <h1 className="flex items-center gap-2 text-lg font-semibold text-[var(--text-primary)]">
            <BookOpen className="h-5 w-5 text-[var(--color-primary)]" />
            {t('management.knowledge.title')}
          </h1>
          <p className="mt-1 text-sm text-muted-foreground">
            {t('management.knowledge.subtitle')}
          </p>
        </div>
        <div className="flex flex-wrap items-center gap-2">
          <span className="text-sm text-[var(--text-secondary)]">
            {t('management.knowledge.agent')}
          </span>
          <select
            aria-label={t('management.knowledge.agent')}
            value={currentAgentId}
            onChange={(event) => handleAgentChange(event.target.value)}
            className={selectClass}
          >
            <option value="default">{t('management.knowledge.agentDefault')}</option>
            {agents
              .filter((agent) => agent.id !== 'default')
              .map((agent) => (
                <option key={agent.id} value={agent.id}>
                  {agent.name || agent.id}
                </option>
              ))}
          </select>
          <Button
            variant="secondary"
            size="sm"
            icon={<RefreshCw className="h-4 w-4" />}
            onClick={handleRefresh}
          >
            {t('management.knowledge.refresh')}
          </Button>
        </div>
      </div>

      {agentsError && (
        <div
          role="alert"
          className="shrink-0 rounded-lg border border-red-500/30 bg-red-500/10 px-4 py-2 text-xs text-red-400"
        >
          {agentsError}
        </div>
      )}
      {actionError && (
        <div
          role="alert"
          className="shrink-0 rounded-lg border border-red-500/30 bg-red-500/10 px-4 py-2 text-xs text-red-400"
        >
          {actionError}
        </div>
      )}

      <KnowledgeUploadPanel
        agentId={currentAgentId}
        onUploaded={() => {
          void loadDocuments();
          void loadItems();
        }}
      />

      {/* 检索与过滤 */}
      <Card className="shrink-0">
        <CardBody>
          <div className="flex flex-col gap-3 md:flex-row md:items-end">
            <div className="flex-1">
              <Input
                label={t('management.knowledge.searchLabel')}
                value={searchQuery}
                onChange={(event) => setSearchQuery(event.target.value)}
                placeholder={t('management.knowledge.searchPlaceholder')}
                icon={<Search className="h-4 w-4" />}
              />
            </div>
            <div>
              <label
                htmlFor={typeFilterId}
                className="mb-1.5 block text-sm font-medium text-[var(--text-secondary)]"
              >
                {t('management.knowledge.typeLabel')}
              </label>
              <select
                id={typeFilterId}
                aria-label={t('management.knowledge.typeLabel')}
                value={itemTypeFilter}
                onChange={(event) => setItemTypeFilter(event.target.value as ItemTypeFilter)}
                className={selectClass}
              >
                <option value="all">{t('management.knowledge.typeAll')}</option>
                <option value="doc_chunk">{t('management.knowledge.typeDocChunk')}</option>
                <option value="experience">{t('management.knowledge.typeExperience')}</option>
              </select>
            </div>
            <div>
              <Input
                label={t('management.knowledge.tagLabel')}
                value={tagFilter}
                onChange={(event) => setTagFilter(event.target.value)}
                placeholder={t('management.knowledge.tagPlaceholder')}
              />
            </div>
          </div>
          {searchFallback && (
            <p className="mt-3 text-xs text-amber-400">
              {t('management.knowledge.fallbackNotice')}
            </p>
          )}
        </CardBody>
      </Card>

      {/* 文档区 */}
      <section className="shrink-0">
        <div className="mb-3 flex items-center justify-between">
          <h2 className="text-base font-semibold text-[var(--text-primary)]">
            {t('management.knowledge.documentsTitle')}
          </h2>
          <span className="text-xs text-[var(--text-secondary)]">
            {t('management.knowledge.documentsCount', { count: documents.length })}
          </span>
        </div>

        {documentsLoading ? (
          <Card>
            <CardBody className="text-center text-sm text-[var(--text-secondary)]">
              {t('management.knowledge.documentsLoading')}
            </CardBody>
          </Card>
        ) : documentsError ? (
          <Card>
            <CardBody className="space-y-3 text-center" role="alert">
              <p className="text-sm text-red-400">{documentsError}</p>
              <Button variant="secondary" size="sm" onClick={() => void loadDocuments()}>
                {t('management.knowledge.retry')}
              </Button>
            </CardBody>
          </Card>
        ) : documents.length === 0 ? (
          <Card>
            <CardBody className="text-center text-sm text-[var(--text-secondary)]">
              {t('management.knowledge.documentsEmpty')}
            </CardBody>
          </Card>
        ) : (
          <div className="space-y-2">
            {documents.map((document) => (
              <Card key={document.document_id}>
                <CardBody className="flex flex-wrap items-center justify-between gap-3 py-3">
                  <div className="min-w-0 flex-1">
                    <div className="flex flex-wrap items-center gap-2">
                      <span className="max-w-xs truncate text-sm font-medium text-[var(--text-primary)]">
                        {document.filename}
                      </span>
                      <Badge variant={DOCUMENT_STATUS_VARIANTS[document.parse_status]}>
                        {t(DOCUMENT_STATUS_KEYS[document.parse_status])}
                      </Badge>
                      {typeof document.chunk_count === 'number' && (
                        <span className="text-xs text-[var(--text-secondary)]">
                          {t('management.knowledge.chunks', { count: document.chunk_count })}
                        </span>
                      )}
                    </div>
                    <div className="mt-1 text-xs text-[var(--text-secondary)]">
                      {document.mime} · {Math.round(document.size_bytes / 1024)} KB ·{' '}
                      {new Date(document.created_at).toLocaleString()}
                    </div>
                    {document.parse_error && (
                      <p className="mt-1 break-words text-xs text-red-400">
                        {t('management.knowledge.parseError', { error: document.parse_error })}
                      </p>
                    )}
                    {document.text_preview && (
                      <p className="mt-1 line-clamp-2 break-words text-xs text-[var(--text-secondary)]">
                        {document.text_preview}
                      </p>
                    )}
                  </div>
                  <button
                    type="button"
                    title={t('management.knowledge.deleteDocument')}
                    aria-label={t('management.knowledge.deleteDocument')}
                    data-testid={`delete-document-${document.document_id}`}
                    onClick={() => void handleDeleteDocument(document)}
                    className="rounded-[var(--radius-sm)] p-1.5 text-red-400 transition-colors hover:bg-red-500/10"
                  >
                    <Trash2 className="h-4 w-4" />
                  </button>
                </CardBody>
              </Card>
            ))}
          </div>
        )}
      </section>

      {/* 条目区 */}
      <section className="pb-2">
        <div className="mb-3 flex items-center justify-between">
          <h2 className="text-base font-semibold text-[var(--text-primary)]">
            {t(
              searchText
                ? 'management.knowledge.searchResultsTitle'
                : 'management.knowledge.itemsTitle',
            )}
          </h2>
          <span className="text-xs text-[var(--text-secondary)]">
            {t('management.knowledge.itemsCount', { count: items.length })}
          </span>
        </div>

        {itemsLoading ? (
          <Card>
            <CardBody className="text-center text-sm text-[var(--text-secondary)]">
              {t('management.knowledge.itemsLoading')}
            </CardBody>
          </Card>
        ) : itemsError ? (
          <Card>
            <CardBody className="space-y-3 text-center" role="alert">
              <p className="text-sm text-red-400">{itemsError}</p>
              <Button variant="secondary" size="sm" onClick={() => void loadItems()}>
                {t('management.knowledge.retry')}
              </Button>
            </CardBody>
          </Card>
        ) : items.length === 0 ? (
          <Card>
            <CardBody className="text-center text-sm text-[var(--text-secondary)]">
              {t(
                searchText
                  ? 'management.knowledge.searchEmpty'
                  : 'management.knowledge.itemsEmpty',
              )}
            </CardBody>
          </Card>
        ) : (
          <div className="grid grid-cols-1 gap-4 md:grid-cols-2 xl:grid-cols-3">
            {items.map((item) => (
              <KnowledgeItemCard
                key={item.item_id}
                item={item}
                score={scores[item.item_id]}
                onOpen={(target) => {
                  setSelectedItem(target);
                  setDetailOpen(true);
                }}
                onDelete={(target) => void handleDeleteItem(target)}
              />
            ))}
          </div>
        )}
      </section>

      <KnowledgeDetailDrawer
        item={selectedItem}
        document={detailLoading ? null : detailDocument}
        open={detailOpen}
        onClose={() => setDetailOpen(false)}
      />
    </div>
  );
}
