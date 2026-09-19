import { expect, test } from '@playwright/test';
import { createAgentViaApi, uniqueName } from './helpers';

async function createTeamViaApi(
  request: import('@playwright/test').APIRequestContext,
  leaderId: string,
  name?: string,
): Promise<{ id: string; name: string }> {
  const teamName = name ?? uniqueName('API Team');
  const response = await request.post('/api/teams', {
    data: { name: teamName, description: 'created by the e2e helper', leader_id: leaderId },
  });
  if (!response.ok()) {
    throw new Error(`create team failed: ${response.status()} ${await response.text()}`);
  }
  const body = await response.json();
  return { id: body.id as string, name: body.name as string };
}

test.describe('Team management page', () => {
  test('empty state offers to create the first team', async ({ page }) => {
    await page.goto('/teams');

    await expect(page.getByRole('heading', { name: '团队管理' })).toBeVisible();
    await expect(page.getByText('暂无团队')).toBeVisible();
    await expect(page.getByRole('link', { name: '创建第一个团队' })).toBeVisible();
  });

  test('lists a team created through the API', async ({ page, request }) => {
    const leader = await createAgentViaApi(request);
    const team = await createTeamViaApi(request, leader.id);

    await page.goto('/teams');

    await expect(page.getByText(team.name)).toBeVisible();
    await expect(page.getByText('暂无团队')).toHaveCount(0);
  });

  test('new team button navigates to the create page', async ({ page }) => {
    await page.goto('/teams');

    await page.getByRole('link', { name: '+ 新建团队' }).click();

    await expect(page).toHaveURL(/\/teams\/new$/);
    await expect(page.getByRole('heading', { name: '创建团队' })).toBeVisible();
  });
});

test.describe('Team create page', () => {
  test('shows a prompt to create an agent when none exist', async ({ page, request }) => {
    const agents = await request.get('/api/agents');
    test.skip((await agents.json()).total > 0, 'agents already exist from earlier specs');

    await page.goto('/teams/new');

    await expect(page.getByText(/暂无可用 Agent/)).toBeVisible();
    await expect(page.getByRole('link', { name: '创建 Agent' })).toBeVisible();
  });

  test('walks through leader, members and team info to create a team', async ({
    page,
    request,
  }) => {
    const leader = await createAgentViaApi(request, uniqueName('Team Leader'));
    const member = await createAgentViaApi(request, uniqueName('Team Member'));
    const teamName = uniqueName('Wizard Team');

    await page.goto('/teams/new');
    await expect(page.getByRole('heading', { name: '选择团队 Leader' })).toBeVisible();

    await page.getByRole('button', { name: new RegExp(leader.name) }).first().click();
    await page.getByRole('button', { name: '下一步', exact: true }).click();

    await expect(page.getByRole('heading', { name: '选择团队成员' })).toBeVisible();
    // The next step stays disabled until at least one member is picked.
    await expect(page.getByRole('button', { name: '下一步', exact: true })).toBeDisabled();
    await page.getByRole('button', { name: new RegExp(member.name) }).first().click();
    await expect(page.getByRole('button', { name: '下一步', exact: true })).toBeEnabled();
    await page.getByRole('button', { name: '下一步', exact: true }).click();

    await expect(page.getByRole('heading', { name: '团队信息' })).toBeVisible();
    await page.getByPlaceholder('例如：内容创作团队').fill(teamName);
    await page.getByPlaceholder('描述团队的功能和目标...').fill('端到端测试团队');
    await page.getByRole('button', { name: '创建团队' }).click();

    await page.waitForURL(/\/teams\/[^/]+$/);

    const listing = await request.get('/api/teams');
    const body = await listing.json();
    const created = body.teams.find((t: { name: string }) => t.name === teamName);
    expect(created).toBeDefined();
    expect(created.leader_id).toBe(leader.id);
    expect(created.member_count).toBeGreaterThanOrEqual(1);
  });

  test('back button returns to the previous step', async ({ page, request }) => {
    const leader = await createAgentViaApi(request);

    await page.goto('/teams/new');
    await page.getByRole('button', { name: new RegExp(leader.name) }).first().click();
    await page.getByRole('button', { name: '下一步', exact: true }).click();
    await expect(page.getByRole('heading', { name: '选择团队成员' })).toBeVisible();

    await page.getByRole('button', { name: '上一步' }).click();

    await expect(page.getByRole('heading', { name: '选择团队 Leader' })).toBeVisible();
  });
});

test.describe('Team detail page', () => {
  test('shows the team name and member list', async ({ page, request }) => {
    const leader = await createAgentViaApi(request);
    const member = await createAgentViaApi(request);
    const created = await request.post('/api/teams', {
      data: {
        name: uniqueName('Detail Team'),
        leader_id: leader.id,
        member_ids: [member.id],
      },
    });
    const team = await created.json();

    await page.goto(`/teams/${team.id}`);

    await expect(page.getByRole('heading', { name: team.name })).toBeVisible();
    await expect(page.getByRole('heading', { name: '团队成员' })).toBeVisible();
    await expect(page.getByText(leader.name)).toBeVisible();
    await expect(page.getByText(member.name)).toBeVisible();
  });

  test('offers an execute entry point', async ({ page, request }) => {
    const leader = await createAgentViaApi(request);
    const team = await createTeamViaApi(request, leader.id);

    await page.goto(`/teams/${team.id}`);

    await page.getByRole('link', { name: '执行任务' }).click();

    await expect(page).toHaveURL(new RegExp(`/teams/${team.id}/execute`));
  });
});

test.describe('Team execution page', () => {
  test('loads for an existing team', async ({ page, request }) => {
    const leader = await createAgentViaApi(request);
    const team = await createTeamViaApi(request, leader.id);

    await page.goto(`/teams/${team.id}/execute`);

    await expect(page).toHaveURL(new RegExp(`/teams/${team.id}/execute`));
  });
});
