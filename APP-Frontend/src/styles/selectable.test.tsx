/**
 * 文本可选中回归测试（全局 user-select 修复）。
 *
 * jsdom 不加载/计算外部样式表，故分两层断言：
 * 1. 样式源文本：globals.css 内容可选区规则存在（内容元素 text + 输入控件 text + 装饰性 UI none）
 * 2. DOM 标记：Markdown 正文等内容容器带 data-selectable（样式规则的实际挂载点）
 */
import { describe, it, expect } from 'vitest';
import { readFileSync } from 'node:fs';
import { render, cleanup } from '@testing-library/react';

import { MarkdownContent } from '@/pages/management/MarkdownContent';

declare const __CXO_PROJECT_ROOT__: string;

const globalsCss = readFileSync(
  `${__CXO_PROJECT_ROOT__}/APP-Frontend/src/styles/globals.css`,
  'utf-8',
);

describe('globals.css 文本可选中', () => {
  it('输入类控件显式可选中', () => {
    expect(globalsCss).toMatch(/input,[\s\S]{0,120}?textarea,[\s\S]{0,220}?user-select:\s*text/);
  });

  it('内容元素在 .app-surface 下可选中', () => {
    expect(globalsCss).toMatch(/\.app-surface[\s\S]{0,700}?user-select:\s*text/);
  });

  it('[data-selectable] 内容容器可选中', () => {
    expect(globalsCss).toMatch(/\[data-selectable\][\s\S]{0,120}?user-select:\s*text/);
  });

  it('装饰性可交互元素保持不可选', () => {
    expect(globalsCss).toMatch(/\[role='button'\][\s\S]{0,400}?user-select:\s*none/);
  });
});

describe('内容容器 data-selectable 标记', () => {
  it('Markdown 正文根节点带 data-selectable', () => {
    const { container } = render(<MarkdownContent content={'正文 **粗体**\n\n```js\nconst a = 1;\n```'} />);
    const root = container.querySelector('[data-selectable]');
    expect(root).not.toBeNull();
    expect(root?.textContent).toContain('粗体');
    cleanup();
  });
});
