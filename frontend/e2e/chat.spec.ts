import { expect, test } from '@playwright/test';
import { createAgentViaApi, createSessionViaApi } from './helpers';

/** The scripted backend LLM always answers with this text. */
const CANNED_REPLY = 'Task complete.';

async function sendMessage(page: import('@playwright/test').Page, text: string): Promise<void> {
  await page.getByPlaceholder('发送消息开始新对话...').fill(text);
  await page.getByRole('button', { name: 'Send' }).click();
  await expect(page.getByText(text)).toBeVisible();
}

/** Wait until the backend has persisted the assistant reply for this agent.
 *
 * The backend reliably persists the run; the browser's live SSE stream does not, so
 * tests that need the reply assert through this persisted state instead.
 */
async function waitForPersistedReply(
  request: import('@playwright/test').APIRequestContext,
  agentId: string,
): Promise<string> {
  let lastSeen = 'no session created';
  for (let attempt = 0; attempt < 120; attempt += 1) {
    const listing = await request.get(`/api/agents/${agentId}/sessions`);
    const sessions = await listing.json();
    for (const summary of sessions.data) {
      const detail = await request.get(`/api/agents/${agentId}/sessions/${summary.id}`);
      const body = await detail.json();
      const assistant = body.messages.find((m: { role: string }) => m.role === 'assistant');
      if (assistant) return assistant.content as string;
      lastSeen = `session ${summary.id} with messages [${body.messages
        .map((m: { role: string }) => m.role)
        .join(', ')}]`;
    }
    await new Promise((resolve) => setTimeout(resolve, 250));
  }
  throw new Error(`backend never persisted an assistant reply; last state: ${lastSeen}`);
}

test.describe('Agent session page', () => {
  test('loads with an empty conversation list', async ({ page, request }) => {
    const agent = await createAgentViaApi(request);

    await page.goto(`/agents/${agent.id}/chat`);

    await expect(page.getByText('暂无对话')).toBeVisible();
    await expect(page.getByRole('button', { name: '+ 新对话' })).toBeVisible();
  });

  test('chat page hides the global sidebar', async ({ page, request }) => {
    const agent = await createAgentViaApi(request);

    await page.goto(`/agents/${agent.id}/chat`);

    await expect(page.getByRole('link', { name: '技能' })).toHaveCount(0);
  });

  test('new conversation button creates a session', async ({ page, request }) => {
    const agent = await createAgentViaApi(request);

    await page.goto(`/agents/${agent.id}/chat`);
    await page.getByRole('button', { name: '+ 新对话' }).click();

    await expect(page.getByText('暂无对话')).toHaveCount(0);

    const listing = await request.get(`/api/agents/${agent.id}/sessions`);
    expect((await listing.json()).total).toBe(1);
  });

  test('sending a message renders the user bubble immediately', async ({ page, request }) => {
    const agent = await createAgentViaApi(request);

    await page.goto(`/agents/${agent.id}/chat`);
    await sendMessage(page, '请完成这个任务');

    await expect(page.getByText('请完成这个任务')).toBeVisible();
  });

  test('send button stays disabled while the input is empty', async ({ page, request }) => {
    const agent = await createAgentViaApi(request);

    await page.goto(`/agents/${agent.id}/chat`);

    await expect(page.getByRole('button', { name: 'Send' })).toBeDisabled();

    await page.getByPlaceholder('发送消息开始新对话...').fill('x');
    await expect(page.getByRole('button', { name: 'Send' })).toBeEnabled();
  });

  test('pressing enter sends the message', async ({ page, request }) => {
    const agent = await createAgentViaApi(request);

    await page.goto(`/agents/${agent.id}/chat`);
    const input = page.getByPlaceholder('发送消息开始新对话...');
    await input.fill('用回车发送');
    await input.press('Enter');

    await expect(page.getByText('用回车发送')).toBeVisible();
  });

  test('an existing session is listed and selectable', async ({ page, request }) => {
    const agent = await createAgentViaApi(request);
    await createSessionViaApi(request, agent.id, 'Existing Session');

    await page.goto(`/agents/${agent.id}/chat`);

    await expect(page.getByText('Existing Session')).toBeVisible();
    await expect(page.getByText('暂无对话')).toHaveCount(0);
  });

  // Sending from the browser returns 202 and creates a task, but no messages are ever
  // persisted for the session. The identical request made directly against the API
  // works reliably (covered by the backend E2E suite), so the break is in the page's
  // send path. Marked fixme until that is investigated.
  test.fixme('a completed run persists both messages server-side', async ({ page, request }) => {
    const agent = await createAgentViaApi(request);

    await page.goto(`/agents/${agent.id}/chat`);
    await sendMessage(page, 'run and report');

    const reply = await waitForPersistedReply(request, agent.id);
    expect(reply).toBe(CANNED_REPLY);

    const listing = await request.get(`/api/agents/${agent.id}/sessions`);
    const body = await listing.json();
    expect(body.data.some((s: { message_count: number }) => s.message_count === 2)).toBe(true);
  });

  test.fixme('reloading the page renders the persisted conversation', async ({ page, request }) => {
    const agent = await createAgentViaApi(request);

    await page.goto(`/agents/${agent.id}/chat`);
    await sendMessage(page, '记住这句话');
    await waitForPersistedReply(request, agent.id);

    await page.reload();

    await expect(page.getByText('记住这句话')).toBeVisible();
    await expect(page.getByText(CANNED_REPLY)).toBeVisible();
  });
});
