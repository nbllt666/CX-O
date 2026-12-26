import { expect, test, type Page, type WebSocketRoute } from '@playwright/test';

/**
 * s0402 第 2 段（E2E）：harden-danmaku-firewall-honeybadger Task 9 前端验证。
 *
 * 覆盖口径（离线可过，不依赖真实后端 / 真实直播源）：
 * 1. 弹幕窗 /#/danmaku：空态 → 注入 `danmaku` 帧（带 msg_id / risk）后出现 →
 *    注入 `danmaku_removed` 后该条淡出并消失（不移位）→ 注入 `danmaku_bite` 后出现反击气泡。
 * 2. 防火墙管理页 /#/firewall：路由可进入；命中统计 / 黑名单 / 拒绝内容三区块渲染；
 *    页面文本中不出现原始 i18n key。
 * 3. 三档视口（1366 / 1024 / 768）下 LiveConsolePage 与 LiveOverlayPage 无横向溢出
 *    （document.documentElement.scrollWidth <= clientWidth）。
 *
 * 帧注入方式：`page.routeWebSocket(/\/ws\/live/)` 建立 Mock WS，页面 open 后由测试
 * 主动 `socket.send()` 下发服务端帧（等价于后端 live_client 广播）。
 *
 * 截图落盘：.trae/specs/harden-danmaku-firewall-honeybadger/evidence/
 * 命名：task9-fe-<页面>-<视口>.png
 */

const EVIDENCE = '../.trae/specs/harden-danmaku-firewall-honeybadger/evidence';
const VIEWPORTS = [1366, 1024, 768] as const;

// ── 后端 Mock 数据（形状对齐 public/interface_stub 与 server/api/routers/firewall.py） ──
const STATS = {
  allowed: 128,
  blocked: 7,
  suspect: 3,
  llm_timeout: 1,
  injection_detected: 2,
  blocklist_size: 2,
};

const BLOCK_ITEMS = [
  { user_id: 'u-1001', reason: '刷屏', expires_at: null, created_at: 1766700000 },
  { user_id: 'u-2002', reason: '注入尝试', expires_at: 1766800000, created_at: 1766700100 },
];

const REJECTED_ITEMS = [0, 1, 2].map((i) => ({
  ts: 1766700000 + i,
  source: 'live',
  user_id: `u-30${i}`,
  username: `观众${i}`,
  content: `非法弹幕${i}`,
  reason: 'keyword',
  decision: 'block',
  risk: 90,
  action: 'withdraw',
  msg_id: `rm-${i}`,
}));

/** 管理页所需全部后端端点（含 /health 连接门） */
async function mockBackend(page: Page): Promise<void> {
  await page.route('**/health', (route) => route.fulfill({ json: { status: 'healthy' } }));
  await page.route(
    (url) => url.pathname.startsWith('/api/'),
    async (route) => {
      const path = new URL(route.request().url()).pathname;
      const method = route.request().method();
      if (path === '/api/firewall/stats') {
        return route.fulfill({ json: { status: 'success', stats: STATS } });
      }
      if (path === '/api/firewall/blocklist' && method === 'GET') {
        return route.fulfill({ json: { status: 'success', items: BLOCK_ITEMS } });
      }
      if (path === '/api/firewall/rejected') {
        return route.fulfill({
          json: { status: 'success', items: REJECTED_ITEMS, total: REJECTED_ITEMS.length },
        });
      }
      if (path === '/api/firewall/v3/config') {
        return route.fulfill({ json: { status: 'success', config: {} } });
      }
      if (path === '/api/config') {
        return route.fulfill({ json: { status: 'success', config: { live: {} } } });
      }
      return route.fulfill({ json: { status: 'success' } });
    },
  );
}

test('E2E 弹幕页：空态 → danmaku 帧出现 → danmaku_removed 淡出消失 → danmaku_bite 反击气泡', async ({
  page,
}) => {
  const pageErrors: Error[] = [];
  page.on('pageerror', (error) => pageErrors.push(error));

  await page.setViewportSize({ width: 1366, height: 768 });

  // Mock /ws/live：**必须先 await 注册**（routeWebSocket 为异步注册，未 await 会与
  // 导航竞态，导致首次连接未被拦截）；随后捕获 socket 供测试主动下发服务端帧。
  let liveSocket: WebSocketRoute | null = null;
  let onFirstSocket: (() => void) | null = null;
  const socketReady = new Promise<void>((resolve) => {
    onFirstSocket = resolve;
  });
  await page.routeWebSocket('**/ws/live**', (socket) => {
    // StrictMode 双挂载会建立两个 socket，最后一次命中即当前活动连接
    liveSocket = socket;
    // 吞掉页面 init 帧（服务端无需回执）
    socket.onMessage(() => {});
    onFirstSocket?.();
  });

  await page.goto('/#/danmaku');
  await expect(page).toHaveTitle('CXO-Pet 弹幕');

  // ── 1) 空态 ──
  const emptyHint = page.getByText(/暂无弹幕|No danmaku yet/);
  await expect(emptyHint).toBeVisible();

  await socketReady;
  await expect(page.getByText(/已连接|Connected/).first()).toBeVisible();
  expect(liveSocket).not.toBeNull();

  // ── 2) 注入一条 danmaku 帧（带 msg_id / risk）──
  liveSocket!.send(
    JSON.stringify({
      type: 'danmaku',
      data: { msg_id: 'msg-e2e-1', content: '测试弹幕一', username: '观众甲', risk: 80 },
    }),
  );
  const row = page.getByText('测试弹幕一');
  await expect(row).toBeVisible();
  await expect(emptyHint).toHaveCount(0);
  // 风险分达阈值 → 行上带 data-risk="high" 警示标记
  await expect(page.locator('[data-risk="high"]')).toHaveCount(1);

  await page.screenshot({ path: `${EVIDENCE}/task9-fe-danmaku-1366.png` });

  // ── 3) 撤回：先淡出不位移，过渡后真正移除 ──
  await page.evaluate(() => {
    const state = { seen: false, fade: false, removed: false };
    (window as unknown as { __dmFade: typeof state }).__dmFade = state;
    state.seen = document.querySelector('[data-risk="high"]') !== null;
    const scan = () => {
      const el = document.querySelector('[data-risk="high"]');
      if (el) {
        state.seen = true;
        if (el.className.includes('opacity-0')) state.fade = true;
      } else if (state.seen) {
        state.removed = true;
      }
    };
    const observer = new MutationObserver(scan);
    observer.observe(document.body, {
      childList: true,
      subtree: true,
      attributes: true,
      attributeFilter: ['class'],
    });
  });

  liveSocket!.send(
    JSON.stringify({ type: 'danmaku_removed', data: { msg_id: 'msg-e2e-1', reason: 'malicious' } }),
  );
  await expect(row).toHaveCount(0, { timeout: 5000 });

  const fadeState = await page.evaluate(
    () => (window as unknown as { __dmFade: { seen: boolean; fade: boolean; removed: boolean } }).__dmFade,
  );
  expect(fadeState.seen).toBe(true);
  // 淡出过渡（opacity-0 + 300ms）确实发生过，而非直接节点删除
  expect(fadeState.fade).toBe(true);
  expect(fadeState.removed).toBe(true);

  // ── 4) 蜜獾反击气泡 ──
  liveSocket!.send(
    JSON.stringify({
      type: 'danmaku_bite',
      data: { text: '嘴欠是要挨咬的，下次记得讲礼貌', target_user: '观众甲' },
    }),
  );
  const bites = page.getByTestId('danmaku-bites');
  await expect(bites).toBeVisible();
  await expect(bites).toContainText(/蜜獾反击|Honey badger bite/);
  await expect(bites).toContainText('嘴欠是要挨咬的');
  await expect(bites).toContainText('观众甲');

  expect(pageErrors).toEqual([]);
});

test('E2E 防火墙管理页：路由进入，统计/黑名单/拒绝列表三区块渲染且无原始 i18n key', async ({
  page,
}) => {
  const pageErrors: Error[] = [];
  page.on('pageerror', (error) => pageErrors.push(error));

  await page.setViewportSize({ width: 1366, height: 900 });
  await mockBackend(page);

  await page.goto('/#/firewall');

  // 区块 1：命中统计（数值来自 Mock 快照，证明数据链路打通而非空壳）
  await expect(page.getByRole('heading', { name: /命中统计|Hit statistics/ })).toBeVisible();
  await expect(page.getByTestId('firewall-stat-allowed')).toHaveText(String(STATS.allowed));
  await expect(page.getByTestId('firewall-stat-blocked')).toHaveText(String(STATS.blocked));
  await expect(page.getByTestId('firewall-stat-injection_detected')).toHaveText(
    String(STATS.injection_detected),
  );

  // 区块 2：审核策略
  await expect(page.getByRole('heading', { name: /审核策略|Moderation policy/ })).toBeVisible();
  await expect(page.getByRole('switch', { name: /启用规则防火墙|Rules firewall on/ })).toBeVisible();

  // 区块 3：黑名单（表格行来自 Mock）
  await expect(page.getByRole('heading', { name: /黑名单|Blocklist/ })).toBeVisible();
  await expect(page.getByRole('cell', { name: 'u-1001', exact: true })).toBeVisible();
  await expect(page.getByRole('cell', { name: 'u-2002', exact: true })).toBeVisible();

  // 区块 4：拒绝内容（分页区间文案 + 首行原文）
  await expect(page.getByRole('heading', { name: /拒绝内容|Rejected content/ })).toBeVisible();
  await expect(page.getByRole('cell', { name: '非法弹幕0', exact: true })).toBeVisible();
  await expect(page.getByText(/1-3 \/ 共 3 条|1-3 \/ 3 total/)).toBeVisible();

  // 无原始 i18n key 泄漏（未翻译 key 会以 management.xxx.yyy 形式出现在文本中）
  const bodyText = await page.locator('#root').innerText();
  expect(bodyText).not.toMatch(/management\.[a-zA-Z]+\./);
  expect(bodyText).not.toMatch(/firewall\.(stats|policy|blocklist|rejected|reason|action|source)\./);

  await page.screenshot({ path: `${EVIDENCE}/task9-fe-firewall-1366.png`, fullPage: true });

  expect(pageErrors).toEqual([]);
});

for (const width of VIEWPORTS) {
  test(`E2E 视口 ${width}：LiveConsolePage 无横向溢出`, async ({ page }) => {
      await page.setViewportSize({ width, height: 800 });
    await mockBackend(page);

    await page.goto('/#/live-console');
    await expect(page.getByText(/直播控制台|Live console/).first()).toBeVisible();
    // 等待懒加载页面与首屏异步查询稳定后再量宽度
    await page.waitForTimeout(800);

    const size = await page.evaluate(() => ({
      scrollWidth: document.documentElement.scrollWidth,
      clientWidth: document.documentElement.clientWidth,
    }));
    expect(size.scrollWidth).toBeLessThanOrEqual(size.clientWidth);

    await page.screenshot({
      path: `${EVIDENCE}/task9-fe-live-console-${width}.png`,
      fullPage: true,
    });
  });

  test(`E2E 视口 ${width}：LiveOverlayPage 无横向溢出`, async ({ page }) => {
      await page.setViewportSize({ width, height: 800 });
    await mockBackend(page);

    await page.goto('/#/live-overlay');
    await expect(page.getByText(/直播分屏|Live overlay/).first()).toBeVisible();
    await page.waitForTimeout(800);

    const size = await page.evaluate(() => ({
      scrollWidth: document.documentElement.scrollWidth,
      clientWidth: document.documentElement.clientWidth,
    }));
    expect(size.scrollWidth).toBeLessThanOrEqual(size.clientWidth);

    await page.screenshot({
      path: `${EVIDENCE}/task9-fe-live-overlay-${width}.png`,
      fullPage: true,
    });
  });
}
