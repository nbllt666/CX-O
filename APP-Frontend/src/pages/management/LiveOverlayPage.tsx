/**
 * 直播分屏页（SubTask 8.2，管理窗内路由 live-overlay + 顶层 OBS 路由 /source/live-overlay）
 *
 * 分屏布局预览/组装：头像区（左 55%）+ 弹幕区（右）+ 字幕区（底部）+ 音频源状态区（左下）。
 * 复用既有渲染链路：PetAvatar（头像）、danmakuFeed + DanmakuList（弹幕）、
 * SubtitleDisplay（字幕）、audioStore（音频状态）。
 *
 * 双形态：
 * - 管理窗内（/live-overlay）：作为内容页预览，提供「预览背景 / 透明」切换；
 * - OBS 顶层路由（/source/live-overlay）：自包含、透明背景、1920×1080，无管理布局依赖，
 *   隐藏控制条以保持采集画面干净。
 */
import { useCallback, useEffect, useReducer, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Eye, Layers, MonitorPlay } from 'lucide-react';
import { PetAvatar, type PetAvatarHandle } from '@/components/pet/PetAvatar';
import DanmakuList from '@/components/danmaku/DanmakuList';
import {
  danmakuFeedReducer,
  initialDanmakuFeedState,
  toDanmakuItem,
} from '@/components/danmaku/danmakuFeed';
import SubtitleDisplay from '@/components/live/SubtitleDisplay';
import { useLiveWebSocket } from '@/hooks/useLiveWebSocket';
import { useLiveLipSync } from '@/hooks/useLiveLipSync';
import { useAudioStore } from '@/store/audioStore';
import { cn } from '@/lib/utils';

const CANVAS_W = 1920;
const CANVAS_H = 1080;
const DARK_PREVIEW_BG = '#14142b';

export default function LiveOverlayPage() {
  const { t } = useTranslation();
  // OBS 独立加载时隐藏管理控制条；由 URL hash 判定（/source/live-overlay）
  const standalone = typeof window !== 'undefined' && window.location.hash.startsWith('#/source/');
  const [previewBg, setPreviewBg] = useState(!standalone);

  const [feed, dispatch] = useReducer(danmakuFeedReducer, initialDanmakuFeedState);
  const [subtitleText, setSubtitleText] = useState('');
  /** 本轮已累计文本的镜像（回调闭包里读 state 会拿到旧值，故以 ref 为准） */
  const accumulatedRef = useRef('');
  /** 上一轮是否已结束：true 表示下一个分片属于新一轮，需要先清空再累加 */
  const roundEndedRef = useRef(true);
  const seqRef = useRef(0);
  // 直播头像句柄：收到新弹幕时触发"读弹幕"视线（仅 VRM 头像生效，2s 后自动复位）
  const petAvatarRef = useRef<PetAvatarHandle>(null);

  const ttsVolume = useAudioStore((s) => s.ttsVolume);
  const micEnabled = useAudioStore((s) => s.micEnabled);

  // OBS 独立加载：根与 body 透明
  useEffect(() => {
    if (!standalone) return;
    document.body.style.background = 'transparent';
    document.documentElement.style.background = 'transparent';
    return () => {
      document.body.style.background = '';
      document.documentElement.style.background = '';
    };
  }, [standalone]);

  // 口型（B1-4）：/ws/live 无音频下行，故以播报时间线（tts_sync/tick/end）经
  // useLiveLipSync 合成口型数据，注入 PetAvatar 的 volumeRef / vowelWeightsRef；
  // 本页只建 WebSocket 与 RAF，不建 AudioContext、不播声音 → 不与桌宠主窗重复出声。
  const lip = useLiveLipSync();

  const applyText = useCallback((next: string) => {
    accumulatedRef.current = next;
    setSubtitleText(next);
  }, []);

  const resetText = useCallback(() => {
    roundEndedRef.current = true;
    applyText('');
  }, [applyText]);

  useLiveWebSocket({
    onDanmaku: (data) => {
      const item = toDanmakuItem(data, Date.now(), seqRef.current++);
      if (item) dispatch({ type: 'append', item });
      // 触发头像"读弹幕"视线（2s 后由 VRMViewer 自动复位）
      petAvatarRef.current?.setReadingDanmaku();
    },
    // 后端 live_client 的 stream 事件只推增量分片（delta），response 事件才推整轮终稿；
    // 旧实现「分片直接替换全文」导致 OBS 字幕只剩最后一个分片、且每片都从头重打。
    // 现按「分片累加 → 终稿校准 → 轮次结束重置」处理（与 SubtitleSourcePage 同口径）：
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
    onTTSSync: lip.onTTSSync,
    onTTSTick: lip.onTTSTick,
    onTTSEnd: lip.onTTSEnd,
    // 首连（空态无副作用）与重连/断线：清空上一轮残留字幕，避免重连后继续拼接旧文本
    onConnect: resetText,
    onDisconnect: () => {
      resetText();
      lip.reset();
    },
  });

  return (
    <div
      className="relative overflow-hidden"
      style={{
        backgroundColor: previewBg ? DARK_PREVIEW_BG : 'transparent',
        width: CANVAS_W,
        height: CANVAS_H,
      }}
    >
      {/* 顶部控制条（管理窗预览时显示；OBS 独立加载隐藏） */}
      {!standalone && (
        <div className="absolute left-3 top-3 z-30 flex items-center gap-2">
          <span className="glass-panel flex items-center gap-1.5 px-3 py-1.5 text-xs text-muted-foreground">
            <MonitorPlay className="h-3.5 w-3.5 text-primary" />
            {t('management.liveOverlay.title')}
          </span>
          <button
            type="button"
            onClick={() => setPreviewBg((v) => !v)}
            className="glass-panel flex items-center gap-1.5 px-3 py-1.5 text-xs text-muted-foreground transition-colors hover:text-foreground"
          >
            {previewBg ? <Eye className="h-3.5 w-3.5" /> : <Layers className="h-3.5 w-3.5" />}
            {previewBg
              ? t('management.liveOverlay.bgPreview')
              : t('management.liveOverlay.bgTransparent')}
          </button>
        </div>
      )}

      {/* 主体：左头像 + 右弹幕 */}
      <div className="absolute inset-0 flex">
        {/* 头像区（左 55%） */}
        <div className="relative" style={{ width: '55%', height: '100%' }}>
          <PetAvatar
            ref={petAvatarRef}
            sceneMode="live"
            volumeRef={lip.volumeRef}
            vowelWeightsRef={lip.vowelWeightsRef}
          />
          <span className="pointer-events-none absolute left-3 top-3 rounded-md bg-black/25 px-2 py-0.5 text-[10px] text-white/60">
            {t('management.liveOverlay.avatarZone')}
          </span>
        </div>

        {/* 弹幕区（右 45%） */}
        <div className="relative flex flex-col p-4" style={{ width: '45%', height: '100%' }}>
          <span className="pointer-events-none absolute right-3 top-2 rounded-md bg-black/25 px-2 py-0.5 text-[10px] text-white/60">
            {t('management.liveOverlay.danmakuZone')}
          </span>
          <div className="mt-4 min-h-0 flex-1">
            <DanmakuList
              items={feed.items}
              pendingCount={feed.pending.length}
              paused={false}
              backgroundOpacity={1}
            />
          </div>
        </div>
      </div>

      {/* 音频源状态区（左下角） */}
      <div className="absolute bottom-4 left-4 z-20 rounded-xl border border-[var(--glass-border)] bg-black/35 px-4 py-2.5 backdrop-blur-md">
        <p className="mb-1 text-[10px] text-white/50">{t('management.liveOverlay.audioZone')}</p>
        <div className="flex items-center gap-3 text-xs text-white/85">
          <span className="flex items-center gap-1.5">
            <span
              className={cn('h-2 w-2 rounded-full', micEnabled ? 'bg-emerald-400' : 'bg-white/25')}
            />
            {micEnabled ? t('management.audioSource.micOn') : t('management.audioSource.micOff')}
          </span>
          <span>{t('management.audioSource.ttsVolume')}: {Math.round(ttsVolume * 100)}%</span>
        </div>
      </div>

      {/* 字幕区（底部居中） */}
      <SubtitleDisplay
        text={subtitleText}
        position="bottom"
        maxLines={2}
        fontSize={30}
        background="rgba(0,0,0,0.55)"
        typingSpeed={40}
      />

      {/* OBS 独立加载：底部来源提示 */}
      {standalone && (
        <div className="pointer-events-none absolute bottom-3 right-4 z-20 rounded-md bg-black/30 px-2 py-0.5 text-[10px] text-white/50">
          {t('management.liveOverlay.obsHint')} · 1920×1080
        </div>
      )}
    </div>
  );
}
