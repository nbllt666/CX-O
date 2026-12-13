/**
 * SubtitleDisplay — 直播字幕显示组件（自包含，无管理布局依赖）。
 *
 * 职责：以打字机逐字效果展示 AI 回复字幕，可定位到底部/顶部/居中，
 * 支持最多行数、字体、颜色、背景、自动淡出。供直播分屏（live-overlay）
 * 与字幕源（subtitle-source）复用；配合透明背景可作为 OBS 浏览器源。
 *
 * 行为口径对齐 CX-O-Frontend components/Live/SubtitleDisplay.tsx。
 */
import { useEffect, useRef, useState } from 'react';
import type { CSSProperties } from 'react';

interface SubtitleDisplayProps {
  text: string;
  enabled?: boolean;
  position?: 'bottom' | 'top' | 'custom';
  maxLines?: number;
  fontSize?: number;
  fontFamily?: string;
  color?: string;
  background?: string;
  typingSpeed?: number;
  autoClear?: boolean;
  clearDelay?: number;
}

export function SubtitleDisplay({
  text,
  enabled = true,
  position = 'bottom',
  maxLines = 3,
  fontSize = 28,
  fontFamily = 'sans-serif',
  color = '#ffffff',
  background = 'rgba(0,0,0,0.6)',
  typingSpeed = 50,
  autoClear = true,
  clearDelay = 5000,
}: SubtitleDisplayProps) {
  const [displayedText, setDisplayedText] = useState('');
  const [isTyping, setIsTyping] = useState(false);
  const [isVisible, setIsVisible] = useState(false);
  /** 字幕容器实测宽度（未布局/测试环境下为 0，此时不做裁剪） */
  const [boxWidth, setBoxWidth] = useState(0);
  const boxRef = useRef<HTMLDivElement | null>(null);

  const rafRef = useRef<number>(0);
  const charIndexRef = useRef(0);
  const lastTimeRef = useRef(0);
  const textRef = useRef(text);
  const prevTextRef = useRef('');
  const clearTimerRef = useRef<ReturnType<typeof setTimeout> | undefined>(undefined);

  const typingConfigRef = useRef({ typingSpeed, autoClear, clearDelay });
  useEffect(() => {
    typingConfigRef.current = { typingSpeed, autoClear, clearDelay };
  }, [typingSpeed, autoClear, clearDelay]);

  useEffect(() => {
    if (rafRef.current) {
      cancelAnimationFrame(rafRef.current);
      rafRef.current = 0;
    }
    if (clearTimerRef.current) {
      clearTimeout(clearTimerRef.current);
      clearTimerRef.current = undefined;
    }

    if (!enabled) {
      setDisplayedText('');
      setIsTyping(false);
      setIsVisible(false);
      prevTextRef.current = '';
      return;
    }

    textRef.current = text;
    if (!text) {
      setDisplayedText('');
      setIsTyping(false);
      setIsVisible(false);
      prevTextRef.current = '';
      return;
    }

    // 增量续接：新文本是上一次文本的前缀扩展（直播字幕按分片累加）时保留已打字进度继续，
    // 否则（新一轮/整段替换）从第一个字重打。否则每来一个分片都会把字幕从头重打一遍。
    const continued = prevTextRef.current.length > 0 && text.startsWith(prevTextRef.current);
    prevTextRef.current = text;
    if (!continued) {
      charIndexRef.current = 0;
      setDisplayedText('');
    }
    setIsTyping(true);
    setIsVisible(true);
    lastTimeRef.current = performance.now();

    const tick = (now: number) => {
      const {
        typingSpeed: speed,
        autoClear: shouldAutoClear,
        clearDelay: delay,
      } = typingConfigRef.current;
      const elapsed = now - lastTimeRef.current;
      if (elapsed >= speed) {
        const charsToAdd = Math.floor(elapsed / speed);
        const newIndex = Math.min(charIndexRef.current + charsToAdd, textRef.current.length);
        charIndexRef.current = newIndex;
        setDisplayedText(textRef.current.slice(0, newIndex));
        lastTimeRef.current = now - (elapsed % speed);

        if (newIndex >= textRef.current.length) {
          setIsTyping(false);
          if (shouldAutoClear && delay > 0) {
            clearTimerRef.current = setTimeout(() => {
              setIsVisible(false);
            }, delay);
          }
          return;
        }
      }
      rafRef.current = requestAnimationFrame(tick);
    };

    rafRef.current = requestAnimationFrame(tick);

    return () => {
      if (rafRef.current) {
        cancelAnimationFrame(rafRef.current);
        rafRef.current = 0;
      }
    };
  }, [text, enabled]);

  useEffect(() => {
    return () => {
      if (rafRef.current) {
        cancelAnimationFrame(rafRef.current);
      }
      if (clearTimerRef.current) {
        clearTimeout(clearTimerRef.current);
      }
    };
  }, []);

  // 容器宽度实测：容器宽度随内容自适应（上限为可用宽度），长文本时量到可用的真实宽度，
  // 用于估算每行可容纳字数；未布局（clientWidth = 0）时不测量，也就不会裁剪。
  useEffect(() => {
    const el = boxRef.current;
    if (!el) return;
    const w = el.clientWidth;
    if (w > 0 && w !== boxWidth) setBoxWidth(w);
  });

  // 累计式字幕（如 live 分片累加、上限 4000 字）会远超 maxLines 行高，
  // 而容器 overflow: hidden 只会把**尾部**新内容裁掉 → 渲染前先取尾部可见窗口。
  // OBS 采集需要稳定画面，故不引入滚动条，只保留最新的 maxLines 行内容。
  const paddingX = 48; // 容器 px-6 左右内边距合计
  const contentWidth = boxWidth - paddingX;
  // 中文等全角字符约合 1 个字宽（fontSize），据此估算每行字数
  const charsPerLine = contentWidth > 0 ? Math.max(1, Math.floor(contentWidth / fontSize)) : 0;
  const visibleChars = charsPerLine * maxLines;
  const visibleText =
    visibleChars > 0 && displayedText.length > visibleChars
      ? displayedText.slice(displayedText.length - visibleChars)
      : displayedText;

  const positionStyle: CSSProperties = (() => {
    switch (position) {
      case 'top':
        return { top: 40, bottom: 'auto' };
      case 'custom':
        return { top: '50%', transform: 'translateY(-50%)' };
      default:
        return { bottom: 40, top: 'auto' };
    }
  })();

  if (!enabled || !isVisible) return null;

  return (
    <div
      className="absolute left-0 right-0 flex justify-center px-4 transition-opacity duration-300"
      style={{ ...positionStyle, zIndex: 20, pointerEvents: 'none' }}
    >
      <div
        ref={boxRef}
        className="rounded-xl px-6 py-3"
        style={{
          backgroundColor: background,
          color,
          fontFamily,
          fontSize: `${fontSize}px`,
          lineHeight: 1.5,
          maxHeight: `${fontSize * 1.5 * maxLines + 24}px`,
          overflow: 'hidden',
          textShadow: '0 1px 3px rgba(0,0,0,0.4)',
        }}
      >
        <span>{visibleText}</span>
        {isTyping && (
          <span
            className="ml-1 inline-block h-[1em] w-[2px] align-middle animate-pulse"
            style={{ backgroundColor: color }}
          />
        )}
      </div>
    </div>
  );
}

export default SubtitleDisplay;
