/**
 * 知识条目详情抽屉：右侧浮层展示全文、标签、重要性、所属文档解析状态 / 预览 / 分块数。
 */
import { useTranslation } from 'react-i18next';
import { X } from 'lucide-react';
import type { KnowledgeDocument, KnowledgeItem } from '@/api/clients/knowledge';
import type { BadgeVariant } from '@/components/ui-v2';
import { Badge, Button } from '@/components/ui-v2';

export interface KnowledgeDetailDrawerProps {
  /** 当前选中的知识条目；未选择时为 null */
  item: KnowledgeItem | null;
  /** 条目所属文档（当 item.document_id 存在时由页面拉取） */
  document?: KnowledgeDocument | null;
  /** 抽屉开关 */
  open: boolean;
  onClose: () => void;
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

const IMPORTANCE_KEYS = [
  'management.knowledge.importance1',
  'management.knowledge.importance2',
  'management.knowledge.importance3',
  'management.knowledge.importance4',
  'management.knowledge.importance5',
] as const;

function formatTime(value: string): string {
  if (!value) return '';
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? value : date.toLocaleString();
}

export function KnowledgeDetailDrawer({
  item,
  document,
  open,
  onClose,
}: KnowledgeDetailDrawerProps) {
  const { t } = useTranslation();
  if (!open) return null;

  const importanceIndex = item
    ? Math.min(Math.max(Math.round(item.importance) - 1, 0), 4)
    : 2;

  return (
    <div
      className="fixed inset-0 z-50 flex justify-end bg-black/50 p-0 backdrop-blur-sm"
      onClick={onClose}
    >
      <aside
        role="dialog"
        aria-modal="true"
        aria-label={t('management.knowledge.detailTitle')}
        className="glass-panel h-full w-full max-w-xl overflow-y-auto p-5"
        onClick={(event) => event.stopPropagation()}
      >
        <div className="mb-4 flex items-center justify-between">
          <h2 className="text-base font-semibold text-[var(--text-primary)]">
            {t('management.knowledge.detailTitle')}
          </h2>
          <button
            type="button"
            onClick={onClose}
            aria-label={t('management.knowledge.close')}
            className="rounded-lg p-1 text-[var(--text-secondary)] transition-colors hover:bg-[rgba(255,255,255,0.08)]"
          >
            <X className="h-4 w-4" />
          </button>
        </div>

        {!item ? (
          <p className="text-sm text-[var(--text-secondary)]">
            {t('management.knowledge.noSelection')}
          </p>
        ) : (
          <div className="space-y-4" data-selectable>
            <section>
              <h3 className="mb-1.5 text-xs font-medium text-[var(--text-secondary)]">
                {t('management.knowledge.fieldTitle')}
              </h3>
              <p className="break-words text-sm text-[var(--text-primary)]">
                {item.title || t('management.knowledge.untitled')}
              </p>
            </section>

            <div className="grid grid-cols-2 gap-4">
              <section>
                <h3 className="mb-1.5 text-xs font-medium text-[var(--text-secondary)]">
                  {t('management.knowledge.fieldType')}
                </h3>
                <Badge variant={item.item_type === 'experience' ? 'anime' : 'secondary'}>
                  {t(
                    item.item_type === 'experience'
                      ? 'management.knowledge.typeExperience'
                      : 'management.knowledge.typeDocChunk',
                  )}
                </Badge>
              </section>
              <section>
                <h3 className="mb-1.5 text-xs font-medium text-[var(--text-secondary)]">
                  {t('management.knowledge.fieldImportance')}
                </h3>
                <span className="text-sm text-[var(--text-primary)]">
                  {t(IMPORTANCE_KEYS[importanceIndex])}（{item.importance}/5）
                </span>
              </section>
            </div>

            <section>
              <h3 className="mb-1.5 text-xs font-medium text-[var(--text-secondary)]">
                {t('management.knowledge.fieldTags')}
              </h3>
              <div className="flex flex-wrap gap-2">
                {item.tags.length > 0 ? (
                  item.tags.map((tag) => (
                    <Badge key={tag} variant="default">
                      {tag}
                    </Badge>
                  ))
                ) : (
                  <span className="text-sm text-[var(--text-secondary)]">
                    {t('management.knowledge.noTags')}
                  </span>
                )}
              </div>
            </section>

            <section>
              <h3 className="mb-1.5 text-xs font-medium text-[var(--text-secondary)]">
                {t('management.knowledge.fieldContent')}
              </h3>
              <p className="whitespace-pre-wrap break-words text-sm text-[var(--text-primary)]">
                {item.content}
              </p>
            </section>

            <section>
              <h3 className="mb-1.5 text-xs font-medium text-[var(--text-secondary)]">
                {t('management.knowledge.fieldDocument')}
              </h3>
              {item.document_id ? (
                <div className="space-y-2">
                  {document ? (
                    <>
                      <div className="flex flex-wrap items-center gap-2">
                        <span className="break-all text-sm text-[var(--text-primary)]">
                          {document.filename}
                        </span>
                        <Badge variant={DOCUMENT_STATUS_VARIANTS[document.parse_status]}>
                          {t(
                            DOCUMENT_STATUS_KEYS[document.parse_status] ??
                              'management.knowledge.statusFailed',
                          )}
                        </Badge>
                        {typeof document.chunk_count === 'number' && (
                          <span className="text-xs text-[var(--text-secondary)]">
                            {t('management.knowledge.chunks', { count: document.chunk_count })}
                          </span>
                        )}
                      </div>
                      {document.parse_error && (
                        <p className="text-xs text-red-400">
                          {t('management.knowledge.parseError', {
                            error: document.parse_error,
                          })}
                        </p>
                      )}
                      <div>
                        <h4 className="mb-1 text-xs font-medium text-[var(--text-secondary)]">
                          {t('management.knowledge.previewLabel')}
                        </h4>
                        <p className="max-h-56 overflow-y-auto whitespace-pre-wrap break-words text-sm text-[var(--text-secondary)]">
                          {document.text_preview || t('management.knowledge.noPreview')}
                        </p>
                      </div>
                    </>
                  ) : (
                    <p className="text-sm text-[var(--text-secondary)]">
                      {t('management.knowledge.documentUnavailable')}
                    </p>
                  )}
                  <p className="break-all text-xs text-[var(--text-secondary)]">
                    document_id：{item.document_id}
                  </p>
                </div>
              ) : (
                <span className="text-sm text-[var(--text-secondary)]">
                  {t('management.knowledge.standaloneEntry')}
                </span>
              )}
            </section>

            <section>
              <h3 className="mb-1.5 text-xs font-medium text-[var(--text-secondary)]">
                {t('management.knowledge.fieldCreatedAt')}
              </h3>
              <span className="text-sm text-[var(--text-primary)]">
                {formatTime(item.created_at)}
              </span>
            </section>

            <div className="flex justify-end border-t border-[var(--glass-border)] pt-4">
              <Button variant="secondary" onClick={onClose}>
                {t('management.knowledge.close')}
              </Button>
            </div>
          </div>
        )}
      </aside>
    </div>
  );
}
