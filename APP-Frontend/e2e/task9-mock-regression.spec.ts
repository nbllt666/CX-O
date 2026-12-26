import { expect, test, type Page } from '@playwright/test';

/**
 * s0402 第 3 段（Mock 回归）：harden-danmaku-firewall-honeybadger Task 9 前端验证。
 *
 * 口径：**所有后端接口走 page.route Mock**（不含真实 8000 端口），重跑管理页关键交互：
 * 1. 保存策略：保存期间按钮 disabled + 文案变「保存中…」；成功后提示；
 * 2. 保存失败：内联错误 + 表单状态回滚（不静默、不留脏状态）；
 * 3. 新增黑名单：空输入禁用 → 填写后提交 → 请求体正确 → 列表新增行 + 成功提示；
 * 4. 解除黑名单：必须二次确认（取消不改动、确认后删行）；
 * 5. 拒绝内容分页：下一页/上一页的 offset 与禁用边界；
 * 6. 空数据不白屏：黑名单/拒绝内容空态 + 加载骨架（出现后消失）。
 */

interface CapturedRequest {
  method: string;
  path: string;
  offset?: string;
  body?: unknown;
}

interface BlockItem {
  user_id: string;
  reason: string;
  expires_at: number | null;
  created_at: number;
}

interface MockState {
  requests: CapturedRequest[];
  blockItems: BlockItem[];
  rejectedTotal: number;
  /** PUT /api/config 是否失败（验证保存失败回滚） */
  putFails: boolean;
  /** PUT /api/config 延迟（验证「保存中」禁用态） */
  putDelayMs: number;
  /** GET /api/firewall/blocklist 延迟（验证加载骨架） */
  blocklistDelayMs: number;
}

function createState(overrides: Partial<MockState> = {}): MockState {
  return {
    requests: [],
    blockItems: [
      { user_id: 'u-1001', reason: '刷屏', expires_at: null, created_at: 1766700000 },
      { user_id: 'u-2002', reason: '注入尝试', expires_at: 1766800000, created_at: 1766700100 },
    ],
    rejectedTotal: 3,
    putFails: false,
    putDelayMs: 0,
    blocklistDelayMs: 0,
    ...overrides,
  };
}

/** 拒绝内容样本（按 offset 生成，含原文用于断言分页切换） */
function rejectedItems(offset: number, limit: number, total: number) {
  const count = Math.max(0, Math.min(limit, total - offset));
  return Array.from({ length: count }, (_, i) => {
    const index = offset + i;
    return {
      ts: 1766700000 + index,
      source: 'live',
      user_id: `u-9${index}`,
      username: `观众${index}`,
      content: `非法弹幕-${index}`,
      reason: 'keyword',
      decision: 'block',
      risk: 90,
      action: 'withdraw',
      msg_id: `rm-${index}`,
    };
  });
}

async function mockApi(page: Page, state: MockState): Promise<void> {
  await page.route('**/health', (route) => route.fulfill({ json: { status: 'healthy' } }));
  await page.route(
    (url) => url.pathname.startsWith('/api/'),
    async (route) => {
      const request = route.request();
      const url = new URL(request.url());
      const path = url.pathname;
      const method = request.method();

      let body: unknown;
      try {
        body = request.postDataJSON();
      } catch {
        body = undefined;
      }
      state.requests.push({ method, path, offset: url.searchParams.get('offset') ?? undefined, body });

      if (path === '/api/firewall/stats') {
        return route.fulfill({
          json: {
            status: 'success',
            stats: {
              allowed: 128,
              blocked: 7,
              suspect: 3,
              llm_timeout: 1,
              injection_detected: 2,
              blocklist_size: state.blockItems.length,
            },
          },
        });
      }
      if (path === '/api/firewall/blocklist' && method === 'GET') {
        if (state.blocklistDelayMs > 0) {
          await new Promise((resolve) => setTimeout(resolve, state.blocklistDelayMs));
        }
        return route.fulfill({ json: { status: 'success', items: state.blockItems } });
      }
      if (path === '/api/firewall/blocklist' && method === 'POST') {
        const payload = body as { user_id?: string; reason?: string; duration_sec?: number | null };
        const item: BlockItem = {
          user_id: payload.user_id ?? '',
          reason: payload.reason ?? '',
          expires_at:
            typeof payload.duration_sec === 'number'
              ? Math.floor(Date.now() / 1000) + payload.duration_sec
              : null,
          created_at: Math.floor(Date.now() / 1000),
        };
        state.blockItems = [...state.blockItems, item];
        return route.fulfill({ json: { status: 'success', item } });
      }
      if (path.startsWith('/api/firewall/blocklist/') && method === 'DELETE') {
        const userId = decodeURIComponent(path.split('/').pop() ?? '');
        state.blockItems = state.blockItems.filter((entry) => entry.user_id !== userId);
        return route.fulfill({ json: { status: 'success' } });
      }
      if (path === '/api/firewall/rejected') {
        const offset = Number(url.searchParams.get('offset') ?? '0');
        const limit = Number(url.searchParams.get('limit') ?? '20');
        return route.fulfill({
          json: {
            status: 'success',
            items: rejectedItems(offset, limit, state.rejectedTotal),
            total: state.rejectedTotal,
          },
        });
      }
      if (path === '/api/firewall/v3/config') {
        return route.fulfill({ json: { status: 'success', config: {} } });
      }
      if (path === '/api/config' && method === 'GET') {
        return route.fulfill({ json: { status: 'success', config: { live: {} } } });
      }
      if (path === '/api/config' && method === 'PUT') {
        if (state.putDelayMs > 0) {
          await new Promise((resolve) => setTimeout(resolve, state.putDelayMs));
        }
        if (state.putFails) {
          return route.fulfill({
            status: 500,
            json: { status: 'error', message: '配置保存失败（Mock 注入）' },
          });
        }
        return route.fulfill({ json: { status: 'success' } });
      }
      return route.fulfill({ json: { status: 'success' } });
    },
  );
}

test('Mock 回归：保存策略期间按钮禁用，成功后提示', async ({ page }) => {
  const state = createState({ putDelayMs: 700 });
  await mockApi(page, state);
  await page.goto('/#/firewall');

  const saveButton = page.getByRole('button', { name: /保存策略|Save policy/ });
  await expect(saveButton).toBeEnabled();
  await saveButton.click();

  // 保存中：按钮禁用 + 文案切换（防重复提交）
  const savingButton = page.getByRole('button', { name: /保存中|Saving/ });
  await expect(savingButton).toBeDisabled();

  await expect(page.getByTestId('firewall-notice')).toContainText(/策略已保存|Policy saved/);
  await expect(saveButton).toBeEnabled();

  const put = state.requests.find((r) => r.method === 'PUT' && r.path === '/api/config');
  expect(put).toBeTruthy();
  expect(put!.body).toMatchObject({ section: 'live' });
  expect((put!.body as { data: { firewall: { enabled: boolean } } }).data.firewall.enabled).toBe(
    true,
  );
});

test('Mock 回归：保存失败后内联报错且开关状态回滚', async ({ page }) => {
  const state = createState({ putFails: true });
  await mockApi(page, state);
  await page.goto('/#/firewall');

  const toggle = page.getByRole('switch', { name: /启用规则防火墙|Rules firewall on/ });
  await expect(toggle).toHaveAttribute('aria-checked', 'true');
  await toggle.click();
  await expect(toggle).toHaveAttribute('aria-checked', 'false');

  await page.getByRole('button', { name: /保存策略|Save policy/ }).click();

  await expect(page.getByTestId('firewall-policy-error')).toBeVisible();
  // 回滚到上次成功保存的值；不出现成功提示（不静默假成功）
  await expect(toggle).toHaveAttribute('aria-checked', 'true');
  await expect(page.getByTestId('firewall-notice')).toHaveCount(0);
});

test('Mock 回归：新增黑名单（空输入禁用 → 提交 → 请求体正确 → 列表新增行）', async ({ page }) => {
  const state = createState();
  await mockApi(page, state);
  await page.goto('/#/firewall');

  const addButton = page.getByRole('button', { name: /^添加$|^Add$/ });
  await expect(addButton).toBeDisabled();

  await page.getByLabel(/用户标识|User ID/).fill('u-9999');
  await page.getByLabel(/^原因$|^Reason$/).fill('测试封禁');
  await expect(addButton).toBeEnabled();
  await addButton.click();

  await expect(page.getByTestId('firewall-notice')).toContainText(/已加入黑名单|Added to blocklist/);
  await expect(page.getByRole('cell', { name: 'u-9999', exact: true })).toBeVisible();

  const post = state.requests.find(
    (r) => r.method === 'POST' && r.path === '/api/firewall/blocklist',
  );
  expect(post?.body).toMatchObject({ user_id: 'u-9999', reason: '测试封禁' });
});

test('Mock 回归：解除黑名单需二次确认（取消不改动，确认后删行）', async ({ page }) => {
  const state = createState();
  await mockApi(page, state);
  await page.goto('/#/firewall');

  const removeButton = page.getByRole('button', { name: '解除 u-1001' });
  const cell = page.getByRole('cell', { name: 'u-1001', exact: true });

  // 取消分支：弹确认框但未发 DELETE，行保留
  await removeButton.click();
  const dialog = page.getByRole('dialog');
  await expect(dialog).toBeVisible();
  await expect(dialog).toContainText(/解除封禁|Unblock/);
  await dialog.getByRole('button', { name: /取消|Cancel/ }).click();
  await expect(dialog).toHaveCount(0);
  await expect(cell).toBeVisible();
  expect(state.requests.filter((r) => r.method === 'DELETE')).toHaveLength(0);

  // 确认分支：DELETE 发出（路径带 user_id），行消失
  await removeButton.click();
  await page.getByRole('button', { name: /确认解除|Confirm/ }).click();
  await expect(cell).toHaveCount(0);
  await expect(page.getByTestId('firewall-notice')).toContainText(/已解除封禁|Unblocked/);
  expect(
    state.requests.some(
      (r) => r.method === 'DELETE' && r.path === '/api/firewall/blocklist/u-1001',
    ),
  ).toBe(true);
});

test('Mock 回归：拒绝内容分页（下一页 offset=20、末页禁用、上一页回落）', async ({ page }) => {
  const state = createState({ rejectedTotal: 25 });
  await mockApi(page, state);
  await page.goto('/#/firewall');

  await expect(page.getByText(/1-20 \/ 共 25 条|1-20 \/ 25 total/)).toBeVisible();

  const nextButton = page.getByRole('button', { name: /下一页|Next/ });
  await expect(nextButton).toBeEnabled();
  await nextButton.click();

  await expect(page.getByText(/21-25 \/ 共 25 条|21-25 \/ 25 total/)).toBeVisible();
  await expect(nextButton).toBeDisabled();
  expect(
    state.requests.some((r) => r.path === '/api/firewall/rejected' && r.offset === '20'),
  ).toBe(true);
  await expect(page.getByRole('cell', { name: '非法弹幕-20', exact: true })).toBeVisible();

  const prevButton = page.getByRole('button', { name: /上一页|Prev/ });
  await prevButton.click();
  await expect(page.getByText(/1-20 \/ 共 25 条|1-20 \/ 25 total/)).toBeVisible();
  await expect(page.getByRole('cell', { name: '非法弹幕-0', exact: true })).toBeVisible();
});

test('Mock 回归：空数据不白屏（骨架出现后消失 + 黑名单/拒绝内容空态）', async ({ page }) => {
  const state = createState({ blockItems: [], rejectedTotal: 0, blocklistDelayMs: 600 });
  await mockApi(page, state);
  await page.goto('/#/firewall');

  // 加载骨架（延迟响应窗口内可见），加载完成后不残留
  await expect(page.getByTestId('firewall-blocklist-skeleton')).toBeVisible();

  await expect(page.getByTestId('firewall-blocklist-empty')).toBeVisible();
  await expect(page.getByTestId('firewall-rejected-empty')).toBeVisible();
  await expect(page.getByTestId('firewall-blocklist-skeleton')).toHaveCount(0);

  // 页面整体未白屏：统计区块与策略区块仍在渲染
  await expect(page.getByTestId('firewall-stat-allowed')).toBeVisible();
  await expect(page.getByRole('heading', { name: /审核策略|Moderation policy/ })).toBeVisible();
});
