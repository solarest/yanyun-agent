import { expect, test } from '@playwright/test';

test.describe('Navigation', () => {
  test('sidebar links route between the three sections', async ({ page }) => {
    await page.goto('/agents');

    await page.getByRole('link', { name: '技能' }).click();
    await expect(page).toHaveURL(/\/skills$/);

    await page.getByRole('link', { name: '团队' }).click();
    await expect(page).toHaveURL(/\/teams$/);

    await page.getByRole('link', { name: 'Agent' }).click();
    await expect(page).toHaveURL(/\/agents$/);
  });

  test('the active section stays highlighted', async ({ page }) => {
    await page.goto('/skills');

    await expect(page.getByRole('link', { name: '技能' })).toHaveClass(/text-primary/);
    await expect(page.getByRole('link', { name: 'Agent' })).not.toHaveClass(/text-primary/);
  });

  test('an unknown route renders nothing rather than crashing', async ({ page }) => {
    await page.goto('/does-not-exist');

    await expect(page.getByRole('heading', { name: 'Agent 管理' })).toHaveCount(0);
  });
});

test.describe('Agent task page', () => {
  test('loads the task view', async ({ page }) => {
    await page.goto('/agent');

    await expect(page.getByRole('heading', { name: 'Agent 任务' })).toBeVisible();
  });

  test('the page stays usable after navigating away and back', async ({ page }) => {
    await page.goto('/agent');
    await expect(page.getByRole('heading', { name: 'Agent 任务' })).toBeVisible();

    await page.goto('/skills');
    await expect(page.getByRole('heading', { name: '技能管理' })).toBeVisible();

    await page.goto('/agent');
    await expect(page.getByRole('heading', { name: 'Agent 任务' })).toBeVisible();
  });
});
