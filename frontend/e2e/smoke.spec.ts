import { expect, test } from '@playwright/test';

test('app boots and routes the root path to the agent list', async ({ page }) => {
  await page.goto('/');

  await expect(page).toHaveURL(/\/agents$/);
  await expect(page.getByRole('heading', { name: 'Agent 管理' })).toBeVisible();
});

test('sidebar exposes the three main sections', async ({ page }) => {
  await page.goto('/agents');

  for (const label of ['技能', 'Agent', '团队']) {
    await expect(page.getByRole('link', { name: label })).toBeVisible();
  }
});

test('empty state offers to create the first agent', async ({ page, request }) => {
  const listing = await request.get('/api/agents');
  test.skip((await listing.json()).total > 0, 'agents already exist from earlier specs');

  await page.goto('/agents');

  await expect(page.getByText('暂无 Agent')).toBeVisible();
  await expect(page.getByRole('link', { name: '创建第一个 Agent' })).toBeVisible();
});
