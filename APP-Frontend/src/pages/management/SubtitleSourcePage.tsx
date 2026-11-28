/**
 * 字幕源页（SubTask 8.2，管理窗内路由 subtitle-source + 顶层 OBS 路由 /source/subtitle-source）
 *
 * 复用 SubtitleDisplay 组件：展示 AI 回复流（Live WS stream/response 事件）的逐字字幕。
 * 自包含 OBS 浏览器源：透明背景、1920×1080、字幕置底，无管理布局依赖。
 */
import { useCallback, useEffect, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import SubtitleDisplay from '@/components/live/SubtitleDisplay';
import { useLiveWebSocket } from '@/hooks/useLiveWebSocket';

/** 单轮字幕字符上限：超出保留尾部，避免长回复在 OBS 里无限增长 */
const MAX_SUBTITLE_CHARS = 4000;

export default function SubtitleSourcePage() {
  const { t } = useTranslation();
  const [subtitleText, setSubtitleText] = useState('');
  /** 本轮已累计文本的镜像（回调闭包里读 state 会拿到旧值，故以 ref 为准） */
  const accumulatedRef = useRef('');
  /** 上一轮是否已结束：true 表示下一个分片属于新一轮，需要先清空再累加 */
  const roundEndedRef = useRef(true);

  const applyText = useCallback((next: string) => {
    const clamped =
      next.length > MAX_SUBTITLE_CHARS ? next.slice(next.length - MAX_SUBTITLE_CHARS) : next;
    accumulatedRef.current = clamped;
    setSubtitleText(clamped);
  }, []);

  const resetText = useCallback(() => {
    roundEndedRef.current = true;
    applyText('');
  }, [applyText]);

  useEffect(() => {
    document.body.style.background = 'transparent';
    document.documentElement.style.background = 'transparent';
    return () => {
      document.body.style.background = '';
      document.documentElement.style.background = '';
    };
  }, []);

  useLiveWebSocket({
    // 后端 live_client 的 stream 事件只推增量分片（delta），response 事件才推整轮终稿；
    // 旧实现「分片直接替换全文」导致 OBS 反复重打且只剩最后一个分片。
    // 现按「分片累加 → 终稿校准 → 轮次结束重置」处理：
    // 协议中没有显式的「轮次开始」事件，故用「上一轮已结束 ⇒ 本分片视为新一轮首片，先重置再累加」替代。
    onStreamContent: (content, meta) => {
      if (meta?.final) {
        // 终稿：以全文为准（累计结果可能因分片丢失/重连而不准），并标记本轮结束
        roundEndedRef.current = true;
        applyText(content);
        return;
      }
      const base = roundEndedRef.current ? '' : accumulatedRef.current;
      roundEndedRef.current = false;
      applyText(base + content);
    },
    // 首连（空态无副作用）与重连/断线：清空上一轮残留字幕，避免重连后继续拼接旧文本
    onConnect: resetText,
    onDisconnect: resetText,
  });

  return (
    <div
      className="relative"
      style={{ backgroundColor: 'transparent', width: 1920, height: 1080 }}
    >
      {!subtitleText && (
        <div className="pointer-events-none absolute inset-x-0 bottom-40 flex justify-center text-lg text-white/30">
          {t('management.subtitleSource.placeholder')}
        </div>
      )}
      <SubtitleDisplay
        text={subtitleText}
        position="bottom"
        maxLines={3}
        fontSize={32}
        background="rgba(0,0,0,0.55)"
        typingSpeed={40}
      />
      <div className="pointer-events-none absolute bottom-3 right-4 rounded-md bg-black/30 px-2 py-0.5 text-[10px] text-white/50">
        {t('management.subtitleSource.obsHint')} · 1920×1080
      </div>
    </div>
  );
}
