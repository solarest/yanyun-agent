import { APIRequestContext, Page } from '@playwright/test';

/**
 * Every spec shares a single backend database for the whole run, so names must be
 * unique per test to avoid collisions.
 */
let counter = 0;

export function uniqueName(prefix: string): string {
  counter += 1;
  return `${prefix} ${Date.now().toString().slice(-6)}-${counter}`;
}

export interface CreatedAgent {
  id: string;
  name: string;
}

export async function createAgentViaApi(
  request: APIRequestContext,
  name?: string,
): Promise<CreatedAgent> {
  const agentName = name ?? uniqueName('API Agent');
  const response = await request.post('/api/agents', {
    data: { name: agentName, description: 'created by the e2e helper', vibes: ['Friendly'] },
  });
  if (!response.ok()) {
    throw new Error(`create agent failed: ${response.status()} ${await response.text()}`);
  }
  const body = await response.json();
  return { id: body.id as string, name: body.name as string };
}

export async function createSessionViaApi(
  request: APIRequestContext,
  agentId: string,
  title?: string,
): Promise<string> {
  const response = await request.post(`/api/agents/${agentId}/sessions`, {
    data: { title: title ?? uniqueName('Session') },
  });
  if (!response.ok()) {
    throw new Error(`create session failed: ${response.status()} ${await response.text()}`);
  }
  const body = await response.json();
  return body.id as string;
}

/** Fill the agent creation wizard through to a persisted agent. */
export async function createAgentViaWizard(page: Page, name: string): Promise<void> {
  await page.goto('/agents/new');

  await page.getByPlaceholder('例如：小助手').fill(name);
  await page
    .getByPlaceholder('帮助你管理日程和提醒的智能助手')
    .fill('Playwright 端到端测试助手');
  await page.getByRole('button', { name: '友好亲切' }).click();

  await page.getByRole('button', { name: '下一步：工具' }).click();
  await page.getByRole('button', { name: '下一步：预览' }).click();
  await page.getByRole('button', { name: '创建 Agent' }).click();

  await page.waitForURL(/\/agents\/[^/]+\/edit$/);
}
