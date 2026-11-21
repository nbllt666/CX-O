/**
 * 知识条目卡片：展示类型 / 标题 / 标签 / 摘要 / 时间，支持打开详情与删除。
 */
import { useTranslation } from 'react-i18next';
import { Trash2 } from 'lucide-react';
import type { KnowledgeItem } from '@/api/clients/knowledge';
import { Badge, Card, CardBody } from '@/components/ui-v2';

export interface KnowledgeItemCardProps {
  item: KnowledgeItem;
  /** 检索命中分数；仅在搜索结果中出现 */
  score?: number;
  onOpen?: (item: KnowledgeItem) => void;
  onDelete?: (item: KnowledgeItem) => void;
}

const IMPORTANCE_KEYS = [
  'management.knowledge.importance1',
  'management.knowledge.importance2',
  'management.knowledge.importance3',
  'management.knowledge.importance4',
  'management.knowledge.importance5',
] as const;

function truncate(value: string, max: number): string {
  return value.length > max ? `${value.slice(0, max)}…` : value;
}

function formatTime(value: string): string {
  if (!value) return '';
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? value : date.toLocaleString();
}

export function KnowledgeItemCard({ item, score, onOpen, onDelete }: KnowledgeItemCardProps) {
  const { t } = useTranslation();
  const displayTitle = item.title || truncate(item.content, 40);
  const importanceIndex = Math.min(Math.max(Math.round(item.importance) - 1, 0), 4);

  return (
    <Card
      hoverable={Boolean(onOpen)}
      className="h-full cursor-pointer"
      onClick={() => onOpen?.(item)}
      data-testid={`knowledge-item-${item.item_id}`}
    >
      <CardBody className="flex h-full flex-col gap-2">
        <div className="flex items-start justify-between gap-2">
          <div className="flex flex-wrap items-center gap-2">
            <Badge variant={item.item_type === 'experience' ? 'anime' : 'secondary'} size="sm">
              {t(
                item.item_type === 'experience'
                  ? 'management.knowledge.typeExperience'
                  : 'management.knowledge.typeDocChunk',
              )}
            </Badge>
            {typeof score === 'number' && (
              <span className="text-xs text-[var(--text-secondary)]">
                {t('management.knowledge.score', { score: score.toFixed(3) })}
              </span>
            )}
          </div>
          {onDelete && (
            <button
              type="button"
              title={t('management.knowledge.deleteItem')}
              aria-label={t('management.knowledge.deleteItem')}
              data-testid={`delete-item-${item.item_id}`}
              onClick={(event) => {
                event.stopPropagation();
                onDelete(item);
              }}
              className="rounded-[var(--radius-sm)] p-1.5 text-red-400 transition-colors hover:bg-red-500/10"
            >
              <Trash2 className="h-4 w-4" />
            </button>
          )}
        </div>

        <h3 className="line-clamp-2 text-sm font-semibold text-[var(--text-primary)]">
          {displayTitle}
        </h3>
        <p className="line-clamp-3 flex-1 text-sm text-[var(--text-secondary)]">
          {truncate(item.content, 160)}
        </p>

        <div className="flex flex-wrap items-center justify-between gap-2">
          <div className="flex flex-wrap items-center gap-1">
            {item.tags.slice(0, 3).map((tag) => (
              <Badge key={tag} variant="default" size="sm">
                {tag}
              </Badge>
            ))}
            {item.tags.length > 3 && (
              <span className="text-xs text-[var(--text-secondary)]">
                +{item.tags.length - 3}
              </span>
            )}
          </div>
          <span className="text-xs text-[var(--text-secondary)]">
            {t(IMPORTANCE_KEYS[importanceIndex])} · {formatTime(item.created_at)}
          </span>
        </div>
      </CardBody>
    </Card>
  );
}
