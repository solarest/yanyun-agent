import { expect, test } from '@playwright/test';
import { createAgentViaApi, createAgentViaWizard, uniqueName } from './helpers';

test.describe('Agent management page', () => {
  test('lists an agent created through the API', async ({ page, request }) => {
    const agent = await createAgentViaApi(request);

    await page.goto('/agents');

    await expect(page.getByRole('heading', { name: 'Agent 管理' })).toBeVisible();
    await expect(page.getByRole('heading', { name: agent.name })).toBeVisible();
    await expect(page.getByText('created by the e2e helper')).toBeVisible();
    await expect(page.getByText('v1')).toBeVisible();
  });

  test('agent card exposes chat, edit and delete actions', async ({ page, request }) => {
    const agent = await createAgentViaApi(request);

    await page.goto('/agents');

    const card = page.locator('.group', { hasText: agent.name });
    await expect(card.getByRole('link', { name: '对话' })).toBeVisible();
    await expect(card.getByRole('link', { name: '编辑' })).toBeVisible();
    await expect(card.getByRole('button', { name: '删除' })).toBeVisible();
  });

  test('chat action navigates to the session page', async ({ page, request }) => {
    const agent = await createAgentViaApi(request);

    await page.goto('/agents');
    await page
      .locator('.group', { hasText: agent.name })
      .getByRole('link', { name: '对话' })
      .click();

    await expect(page).toHaveURL(new RegExp(`/agents/${agent.id}/chat`));
  });

  test('delete dialog cancels without removing the agent', async ({ page, request }) => {
    const agent = await createAgentViaApi(request);

    await page.goto('/agents');
    await page
      .locator('.group', { hasText: agent.name })
      .getByRole('button', { name: '删除' })
      .click();

    await expect(page.getByRole('heading', { name: '删除 Agent' })).toBeVisible();
    await page.getByRole('button', { name: '取消' }).click();

    await expect(page.getByRole('heading', { name: agent.name })).toBeVisible();
  });

  test('delete dialog removes the agent from the list', async ({ page, request }) => {
    const agent = await createAgentViaApi(request);

    await page.goto('/agents');
    await page
      .locator('.group', { hasText: agent.name })
      .getByRole('button', { name: '删除' })
      .click();

    await page
      .getByRole('button', { name: '删除', exact: true })
      .last()
      .click();

    await expect(page.getByRole('heading', { name: agent.name })).toHaveCount(0);

    const check = await request.get(`/api/agents/${agent.id}`);
    expect(check.status()).toBe(404);
  });
});

test.describe('Agent creation wizard', () => {
  test('next step stays disabled until required fields are filled', async ({ page }) => {
    await page.goto('/agents/new');

    const next = page.getByRole('button', { name: '下一步：工具' });
    await expect(next).toBeDisabled();

    await page.getByPlaceholder('例如：小助手').fill(uniqueName('Wizard'));
    await expect(next).toBeDisabled();

    await page.getByPlaceholder('帮助你管理日程和提醒的智能助手').fill('desc');
    await expect(next).toBeDisabled();

    await page.getByRole('button', { name: '友好亲切' }).click();
    await expect(next).toBeEnabled();
  });

  test('vibe selection is capped at three', async ({ page }) => {
    await page.goto('/agents/new');

    await page.getByRole('button', { name: '专业严谨' }).click();
    await page.getByRole('button', { name: '友好亲切' }).click();
    await page.getByRole('button', { name: '创意丰富' }).click();

    await expect(page.getByRole('button', { name: '简洁直接' })).toBeDisabled();
  });

  test('completing the wizard persists the agent and opens the editor', async ({
    page,
    request,
  }) => {
    const name = uniqueName('Wizard Agent');

    await createAgentViaWizard(page, name);

    await expect(page).toHaveURL(/\/agents\/[^/]+\/edit$/);
    await expect(page.getByRole('heading', { name })).toBeVisible();

    const listing = await request.get('/api/agents');
    const body = await listing.json();
    expect(body.data.some((a: { name: string }) => a.name === name)).toBe(true);
  });

  test('cancel returns to the agent list', async ({ page }) => {
    await page.goto('/agents/new');

    await page.getByRole('button', { name: '取消' }).click();

    await expect(page).toHaveURL(/\/agents$/);
  });
});

test.describe('Agent edit page', () => {
  test('shows all seven configuration tabs', async ({ page, request }) => {
    const agent = await createAgentViaApi(request);

    await page.goto(`/agents/${agent.id}/edit`);

    for (const label of [
      'IDENTITY.md',
      'SOUL.md',
      'AGENTS.md',
      'BOOTSTRAP.md',
      'MEMORY.md',
      'TOOLS.md',
      'USER.md',
    ]) {
      await expect(page.getByRole('button', { name: label })).toBeVisible();
    }
  });

  test('save stays disabled until content changes', async ({ page, request }) => {
    const agent = await createAgentViaApi(request);

    await page.goto(`/agents/${agent.id}/edit`);

    const save = page.getByRole('button', { name: '保存', exact: true });
    await expect(save).toBeDisabled();

    await page.getByPlaceholder('输入 IDENTITY.md 内容...').fill('# edited identity');
    await expect(save).toBeEnabled();
  });

  test('saving bumps the configuration version', async ({ page, request }) => {
    const agent = await createAgentViaApi(request);

    await page.goto(`/agents/${agent.id}/edit`);
    await page.getByPlaceholder('输入 IDENTITY.md 内容...').fill('# version two');
    await page.getByRole('button', { name: '保存', exact: true }).click();

    await expect(page.getByText('Config v2')).toBeVisible();

    const detail = await request.get(`/api/agents/${agent.id}/config`);
    const config = await detail.json();
    expect(config.config_version).toBe(2);
    expect(config.identity_md).toBe('# version two');
  });

  test('switching tabs shows that file content', async ({ page, request }) => {
    const agent = await createAgentViaApi(request);

    await page.goto(`/agents/${agent.id}/edit`);
    await page.getByRole('button', { name: 'SOUL.md' }).click();

    await expect(page.getByPlaceholder('输入 SOUL.md 内容...')).toBeVisible();
  });

  test('back button returns to the agent list', async ({ page, request }) => {
    const agent = await createAgentViaApi(request);

    await page.goto(`/agents/${agent.id}/edit`);
    await page.getByRole('button', { name: '← 返回' }).click();

    await expect(page).toHaveURL(/\/agents$/);
  });
});
