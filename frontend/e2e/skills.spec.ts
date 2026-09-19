import { expect, test } from '@playwright/test';
import { fileURLToPath } from 'url';

const FIXTURES = fileURLToPath(new URL('./fixtures', import.meta.url));

function fixture(name: string): string {
  return `${FIXTURES}/${name}`;
}

async function uploadSkill(page: import('@playwright/test').Page, zip: string): Promise<void> {
  await page.getByRole('button', { name: '+ 上传技能' }).click();
  await expect(page.getByRole('heading', { name: '上传技能' })).toBeVisible();
  await page.locator('input[type="file"]').setInputFiles(fixture(zip));
}

function skillCard(
  page: import('@playwright/test').Page,
  name: string,
): import('@playwright/test').Locator {
  return page
    .locator('div.rounded-xl')
    .filter({ has: page.getByRole('heading', { name }) });
}

test.describe('Skill management page', () => {
  test('empty state offers to upload the first skill', async ({ page, request }) => {
    const listing = await request.get('/api/skills');
    test.skip((await listing.json()).total > 0, 'skills already exist from earlier specs');

    await page.goto('/skills');

    await expect(page.getByRole('heading', { name: '技能管理' })).toBeVisible();
    await expect(page.getByText('暂无技能')).toBeVisible();
    await expect(page.getByRole('button', { name: '上传第一个技能' })).toBeVisible();
  });

  test('uploading a ZIP creates the skill', async ({ page, request }) => {
    await page.goto('/skills');
    await uploadSkill(page, 'demo-skill-1.zip');

    await expect(page.getByRole('heading', { name: 'E2E Demo Skill 1' })).toBeVisible({
      timeout: 15_000,
    });

    const listing = await request.get('/api/skills');
    const body = await listing.json();
    expect(body.data.some((s: { name: string }) => s.name === 'E2E Demo Skill 1')).toBe(true);
  });

  test('the uploaded skill shows its parsed description', async ({ page }) => {
    await page.goto('/skills');
    await uploadSkill(page, 'demo-skill-2.zip');

    await expect(page.getByRole('heading', { name: 'E2E Demo Skill 2' })).toBeVisible({
      timeout: 15_000,
    });
    await expect(
      page.getByText('Fixture skill number 2 for Playwright.', { exact: true }),
    ).toBeVisible();
  });

  test('uploading a non-ZIP file shows an error', async ({ page }) => {
    await page.goto('/skills');
    await page.getByRole('button', { name: '+ 上传技能' }).click();

    await page.locator('input[type="file"]').setInputFiles({
      name: 'not-a-skill.txt',
      mimeType: 'text/plain',
      buffer: Buffer.from('# no zip here'),
    });

    await expect(page.getByText(/ZIP/i).first()).toBeVisible({ timeout: 15_000 });
  });

  test('the toggle switch reflects the enabled state', async ({ page, request }) => {
    await page.goto('/skills');
    await uploadSkill(page, 'demo-skill-3.zip');
    await expect(page.getByRole('heading', { name: 'E2E Demo Skill 3' })).toBeVisible({
      timeout: 15_000,
    });

    const toggle = page
      .locator('div.rounded-xl')
      .filter({ has: page.getByRole('heading', { name: 'E2E Demo Skill 3' }) })
      .locator('button')
      .first();
    await expect(toggle).toHaveClass(/bg-primary/);

    await toggle.click();

    const listing = await request.get('/api/skills');
    const skill = (await listing.json()).data.find(
      (s: { name: string }) => s.name === 'E2E Demo Skill 3',
    );
    expect(skill.enabled).toBe(false);
  });

  test('delete dialog cancels without removing the skill', async ({ page }) => {
    await page.goto('/skills');
    await uploadSkill(page, 'demo-skill-4.zip');
    await expect(page.getByRole('heading', { name: 'E2E Demo Skill 4' })).toBeVisible({
      timeout: 15_000,
    });

    await skillCard(page, 'E2E Demo Skill 4').getByRole('button', { name: '删除' }).click();
    await expect(page.getByRole('heading', { name: '删除技能' })).toBeVisible();

    await page.getByRole('button', { name: '取消' }).click();

    await expect(page.getByRole('heading', { name: 'E2E Demo Skill 4' })).toBeVisible();
  });

  test('confirming delete removes the skill', async ({ page, request }) => {
    await page.goto('/skills');
    await uploadSkill(page, 'demo-skill-5.zip');
    await expect(page.getByRole('heading', { name: 'E2E Demo Skill 5' })).toBeVisible({
      timeout: 15_000,
    });

    await skillCard(page, 'E2E Demo Skill 5').getByRole('button', { name: '删除' }).click();
    await page.getByRole('button', { name: '删除', exact: true }).last().click();

    await expect(page.getByRole('heading', { name: 'E2E Demo Skill 5' })).toHaveCount(0);

    const listing = await request.get('/api/skills');
    const body = await listing.json();
    expect(body.data.some((s: { name: string }) => s.name === 'E2E Demo Skill 5')).toBe(false);
  });

  test('the reupload dialog opens for an existing skill', async ({ page }) => {
    await page.goto('/skills');

    const listing = await page.request.get('/api/skills');
    test.skip((await listing.json()).total === 0, 'no skill available to reupload');

    await page.getByRole('button', { name: '重新上传' }).first().click();

    await expect(page.getByRole('heading', { name: '重新上传' })).toBeVisible();
  });
});
