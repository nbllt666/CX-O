import { describe, expect, it } from 'vitest';
import { readdirSync, readFileSync } from 'node:fs';
import path from 'node:path';

import enUS from './locales/en-US.json';
import zhCN from './locales/zh-CN.json';
import { changeLanguage } from './index';

// vite.config 编译期注入的仓库根绝对路径（与 boneControlCatalog.test.ts 同口径）
declare const __CXO_PROJECT_ROOT__: string;

/**
 * i18n 语言一致性守卫（GN-004 第八轮 O-19 / O-20）。
 *
 * 背景：2026-10-01 发现 `management.autonomy.subtitle` 在 zh-CN 含"焦点"而 en-US 缺失
 * （语言不对称），且该文案**无任何自动化断言覆盖**，只能靠人工 checklist 校验；
 * 同期还清理了若干把已删除的"预算（成本告警）"能力描述为现存的词条。
 * 本文件把"语言不对称"与"已删能力词条回流"两类问题固化为可执行断言，防止静默回归。
 */

/** 已知的语言不对称例外：**当前为空**（原有的 en 独有孤儿键 `management.audioPanel.clientsOnline`
 *  已于 2026-10-02 删除——该键在 src 内零引用，补 zh 译文等于为不可见文案新增内容；
 *  删除后两语言完全对称）。若未来确实需要该键，应同时写入两份 locale。 */
const KNOWN_EN_ONLY_KEYS: string[] = [];

/** 把嵌套词条扁平化为 "a.b.c" 形式的键路径（对象视为分支，其余视为叶子）。 */
function keyPaths(node: unknown, prefix = ''): string[] {
  if (node === null || typeof node !== 'object') return prefix ? [prefix] : [];
  const paths: string[] = [];
  for (const [key, value] of Object.entries(node as Record<string, unknown>)) {
    const path = prefix ? `${prefix}.${key}` : key;
    if (value !== null && typeof value === 'object') {
      paths.push(...keyPaths(value, path));
    } else {
      paths.push(path);
    }
  }
  return paths;
}

describe('i18n 语言一致性守卫', () => {
  it('zh-CN 与 en-US 的键结构对称（已知例外显式登记）', () => {
    const zh = keyPaths(zhCN).sort();
    const en = keyPaths(enUS).sort();
    expect(en.filter((key) => !zh.includes(key))).toEqual(KNOWN_EN_ONLY_KEYS);
    expect(zh.filter((key) => !en.includes(key))).toEqual([]);
  });

  it('autonomy 副标题在两语言均声明「焦点」维度（GN-004 O-19 防回归）', () => {
    expect(zhCN.management.autonomy.subtitle).toContain('焦点');
    expect(enUS.management.autonomy.subtitle).toMatch(/focus/i);
  });

  it('词条中不含已删除的「预算 / 成本告警」能力残留', () => {
    expect(JSON.stringify(zhCN)).not.toMatch(/预算|超支/);
    expect(JSON.stringify(enUS)).not.toMatch(/budget|overspend/i);
  });
});

/**
 * 「源码键 ⊆ locale 键」守卫。
 *
 * 背景（2026-11-28）：`pet.avatar.loadFailed / fileNotFound / notConfigured` 三个键在
 * Live2DViewer / VRMViewer 里被 `t()` 使用，但 zh-CN 与 en-US **同时缺失**——上方的
 * 语言对称断言查不出「两边都缺」，用户只能看到裸键 `pet.avatar.loadFailed`。
 * 本守卫直接把「源码里出现的字面量键必须能在两份 locale 中解析」固化为断言。
 *
 * 动态键说明：正则只提取字面量首参，像 `t(\`management.${section}.title\`)` 这类拼接键
 * 无法静态求值，因此**不会**进入断言（也就不需要登记白名单）；导航标题之类的
 * 「字面量 + 变量传入 t()」场景由下方的 `titleKey:` 提取覆盖。
 */

/** 明确允许缺失的源码键（当前为空）。新增条目必须写明「为什么它可以不在 locale 里」。 */
const SOURCE_KEY_ALLOWLIST: string[] = [];

/** 「模块.子键」形式的点分键（locale 的叶子键形态）。 */
const DOTTED_KEY_RE = /^[a-z][A-Za-z0-9_]*(?:\.[A-Za-z0-9_]+)+$/;
/** `t('a.b')` / `t("a.b")`；排除成员调用（`foo.t(`）与动态首参。 */
const T_CALL_RE = /(?<![\w$.])t\(\s*(['"])([^'"`\\]+)\1/g;
/** `titleKey: 'a.b'`——路由标题以字面量声明、再被 `t(entry.titleKey)` 消费。 */
const TITLE_KEY_RE = /\btitleKey:\s*(['"])([^'"`\\]+)\1/g;

const SRC_DIR = path.resolve(__CXO_PROJECT_ROOT__, 'APP-Frontend/src');

/** 递归收集 src 下参与构建的源码（排除测试文件与测试辅助）。 */
function collectSourceFiles(dir: string = SRC_DIR, out: string[] = []): string[] {
  for (const entry of readdirSync(dir, { withFileTypes: true })) {
    const full = path.join(dir, entry.name);
    if (entry.isDirectory()) {
      if (entry.name === 'test') continue;
      collectSourceFiles(full, out);
    } else if (/\.(ts|tsx)$/.test(entry.name) && !/\.test\.tsx?$/.test(entry.name)) {
      out.push(full);
    }
  }
  return out;
}

/** 提取源码中所有字面量 i18n 键，返回 键 → 出现位置 的映射。 */
function collectSourceKeys(): Map<string, string[]> {
  const found = new Map<string, string[]>();
  const record = (key: string, file: string) => {
    if (!DOTTED_KEY_RE.test(key)) return;
    const files = found.get(key) ?? [];
    files.push(file);
    found.set(key, files);
  };

  for (const file of collectSourceFiles()) {
    const text = readFileSync(file, 'utf8');
    const relative = path.relative(SRC_DIR, file).replace(/\\/g, '/');
    for (const match of text.matchAll(T_CALL_RE)) record(match[2], relative);
    for (const match of text.matchAll(TITLE_KEY_RE)) record(match[2], relative);
  }
  return found;
}

describe('i18n 源码键覆盖守卫', () => {
  it('源码字面量键全部存在于 zh-CN / en-US（双缺失防回归）', () => {
    const zh = new Set(keyPaths(zhCN));
    const en = new Set(keyPaths(enUS));

    const missing = [...collectSourceKeys()]
      .filter(([key]) => !zh.has(key) || !en.has(key))
      .filter(([key]) => !SOURCE_KEY_ALLOWLIST.includes(key))
      .sort(([a], [b]) => a.localeCompare(b))
      .map(([key, files]) => `${key}  (${[...new Set(files)].join(', ')})`);

    expect(
      missing,
      `以下键在源码中被使用，但 locale 缺失（zh-CN / en-US 需同时补齐）：\n${missing.join('\n')}`,
    ).toEqual([]);
  });

  it('切换语言时同步 <html lang>（已知缺陷防回归）', async () => {
    await changeLanguage('en-US');
    expect(document.documentElement.lang).toBe('en-US');

    await changeLanguage('zh-CN');
    expect(document.documentElement.lang).toBe('zh-CN');
  });
});

