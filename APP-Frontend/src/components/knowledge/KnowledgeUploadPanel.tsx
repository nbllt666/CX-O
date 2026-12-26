/**
 * 知识库上传面板：文件选择（含拖拽）+ 标题 / 标签输入 + 上传进度 + 错误提示。
 *
 * 上传成功后清空选择并回调 `onUploaded`，由页面统一刷新文档与条目列表。
 */
import { useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { knowledgeApi } from '@/api/clients/knowledge';
import { Button, Card, CardBody, Input } from '@/components/ui-v2';

export interface KnowledgeUploadPanelProps {
  /** 当前知识库所属 agent；上传时写入 multipart 的 agent_id 字段 */
  agentId: string;
  /** 上传成功后回调，由页面统一刷新列表 */
  onUploaded?: () => void;
}

/** 将上传异常转为用户可理解的文案（request 已归一化为 Error） */
function resolveUploadError(error: unknown, fallback: string): string {
  if (error instanceof Error && error.message) {
    return `${fallback} ${error.message}`;
  }
  return fallback;
}

export function KnowledgeUploadPanel({ agentId, onUploaded }: KnowledgeUploadPanelProps) {
  const { t } = useTranslation();
  const fileInputRef = useRef<HTMLInputElement>(null);
  const [pendingFiles, setPendingFiles] = useState<File[]>([]);
  const [title, setTitle] = useState('');
  const [tagsInput, setTagsInput] = useState('');
  const [progress, setProgress] = useState(0);
  const [isUploading, setIsUploading] = useState(false);
  const [isDragOver, setIsDragOver] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);

  const pickFiles = (files: FileList | null) => {
    if (!files || files.length === 0) return;
    setPendingFiles(Array.from(files));
    setError(null);
    setNotice(null);
    setProgress(0);
  };

  const handleUpload = async () => {
    if (pendingFiles.length === 0 || isUploading) return;
    setIsUploading(true);
    setError(null);
    setNotice(null);
    setProgress(0);

    const tags = tagsInput
      .split(/[,，]/)
      .map((tag) => tag.trim())
      .filter(Boolean);

    let deduplicatedCount = 0;
    try {
      for (const file of pendingFiles) {
        const formData = new FormData();
        formData.append('file', file);
        formData.append('agent_id', agentId);
        formData.append('tags', JSON.stringify(tags));
        if (title.trim()) {
          formData.append('title', title.trim());
        }
        const result = await knowledgeApi.uploadDocument(formData, (percent) =>
          setProgress(percent),
        );
        if (result.deduplicated) {
          deduplicatedCount += 1;
        }
      }

      setNotice(
        deduplicatedCount > 0
          ? t('management.knowledge.uploadSuccessDedup', {
              count: pendingFiles.length,
              dedup: deduplicatedCount,
            })
          : t('management.knowledge.uploadSuccess', { count: pendingFiles.length }),
      );
      setPendingFiles([]);
      setTitle('');
      setTagsInput('');
      setProgress(0);
      if (fileInputRef.current) {
        fileInputRef.current.value = '';
      }
      onUploaded?.();
    } catch (uploadError) {
      setError(resolveUploadError(uploadError, t('management.knowledge.uploadFailed')));
    } finally {
      setIsUploading(false);
    }
  };

  return (
    <Card className="shrink-0">
      <CardBody className="space-y-4">
        <h2 className="text-sm font-semibold text-[var(--text-primary)]">
          {t('management.knowledge.uploadTitle')}
        </h2>

        <div
          onDragOver={(event) => {
            event.preventDefault();
            setIsDragOver(true);
          }}
          onDragLeave={() => setIsDragOver(false)}
          onDrop={(event) => {
            event.preventDefault();
            setIsDragOver(false);
            pickFiles(event.dataTransfer.files);
          }}
          className={
            'rounded-[var(--radius-lg)] border-2 border-dashed px-4 py-6 text-center transition-colors ' +
            (isDragOver
              ? 'border-[var(--color-accent)] bg-[rgba(255,255,255,0.08)]'
              : 'border-[var(--glass-border)]')
          }
        >
          <p className="mb-2 text-sm text-[var(--text-secondary)]">
            {t('management.knowledge.uploadHint')}
          </p>
          <p className="mb-3 text-xs text-[var(--text-secondary)]">
            {t('management.knowledge.uploadTypes')}
          </p>
          <input
            ref={fileInputRef}
            type="file"
            multiple
            aria-label={t('management.knowledge.chooseFiles')}
            data-testid="knowledge-file-input"
            className="hidden"
            onChange={(event) => pickFiles(event.target.files)}
          />
          <Button
            variant="secondary"
            size="sm"
            onClick={() => fileInputRef.current?.click()}
            disabled={isUploading}
          >
            {t('management.knowledge.chooseFiles')}
          </Button>
          {pendingFiles.length > 0 && (
            <p className="mt-3 break-words text-xs text-[var(--text-secondary)]">
              {t('management.knowledge.selectedFiles', {
                count: pendingFiles.length,
                names: pendingFiles.map((file) => file.name).join('、'),
              })}
            </p>
          )}
        </div>

        <div className="grid grid-cols-1 gap-4 md:grid-cols-2">
          <Input
            label={t('management.knowledge.tagsLabel')}
            value={tagsInput}
            onChange={(event) => setTagsInput(event.target.value)}
            placeholder={t('management.knowledge.tagsPlaceholder')}
            disabled={isUploading}
          />
          <Input
            label={t('management.knowledge.titleLabel')}
            value={title}
            onChange={(event) => setTitle(event.target.value)}
            placeholder={t('management.knowledge.titlePlaceholder')}
            disabled={isUploading}
          />
        </div>

        {isUploading && (
          <div>
            <div className="mb-1 flex items-center justify-between text-xs text-[var(--text-secondary)]">
              <span>{t('management.knowledge.uploading')}</span>
              <span>{progress}%</span>
            </div>
            <div className="h-1.5 w-full overflow-hidden rounded-full bg-[rgba(255,255,255,0.08)]">
              <div
                className="h-full bg-[var(--color-primary)] transition-[width] duration-fast"
                style={{ width: `${progress}%` }}
              />
            </div>
          </div>
        )}

        {error && (
          <p role="alert" className="text-sm text-red-400">
            {error}
          </p>
        )}
        {notice && <p className="text-sm text-emerald-500">{notice}</p>}

        <div className="flex justify-end">
          <Button
            onClick={() => void handleUpload()}
            loading={isUploading}
            disabled={pendingFiles.length === 0 || isUploading}
          >
            {t('management.knowledge.startUpload')}
          </Button>
        </div>
      </CardBody>
    </Card>
  );
}
