import assert from 'node:assert/strict';
import { after, before, test } from 'node:test';
import { createElement } from 'react';
import renderer from 'react-test-renderer';
import { createServer } from 'vite';

const { act, create } = renderer;
let vite;
let AgentEditPage;
let agentApi;
let router;

before(async () => {
  vite = await createServer({
    server: { middlewareMode: true, ws: false, watch: null },
    ssr: {
      noExternal: ['react-router-dom', 'react-router'],
      resolve: { conditions: ['module', 'import'] },
    },
    optimizeDeps: { noDiscovery: true },
  });
  router = await vite.ssrLoadModule('react-router-dom');
  ({ AgentEditPage } = await vite.ssrLoadModule('/src/presentation/pages/AgentEditPage.tsx'));
  ({ agentApi } = await vite.ssrLoadModule('/src/infrastructure/api/agentApi.ts'));
});
after(() => vite?.close());

const catalog = [
  ['lookup', 'web_search'], ['read', 'file'], ['write', 'file'], ['probe', 'custom'],
].map(([name, category]) => ({ name, category, description: name, parameters: [], returns: '' }));

function nodeText(node) {
  return typeof node === 'string' ? node : node.children.map(nodeText).join('');
}

async function mount(t, path, toolsMd = '', listTools = async () => ({ tools: catalog, total: catalog.length })) {
  const config = {
    identity_md: '', soul_md: '', agents_md: '', bootstrap_md: '',
    memory_md: '', tools_md: toolsMd, user_md: '', config_version: 1,
  };
  const agent = {
    ...config, id: 'a', name: 'Agent', vibes: [], description: '',
    created_at: '2026-01-01T00:00:00Z', updated_at: null,
  };
  const submitted = [];
  t.mock.method(agentApi, 'listTools', listTools);
  t.mock.method(agentApi, 'get', async () => agent);
  t.mock.method(agentApi, 'create', async (data) => { submitted.push(data.tools_md); return agent; });
  t.mock.method(agentApi, 'updateConfig', async (_id, data) => {
    submitted.push(data.tools_md);
    return { ...config, ...data, config_version: 2 };
  });

  let view;
  await act(async () => {
    const { MemoryRouter, Routes, Route } = router;
    view = create(createElement(MemoryRouter, { initialEntries: [path] },
      createElement(Routes, null,
        createElement(Route, { path: '/agents/new', element: createElement(AgentEditPage) }),
        createElement(Route, { path: '/agents/:id/edit', element: createElement(AgentEditPage) }),
      )));
  });
  t.after(() => act(() => view.unmount()));
  const button = (label) => {
    const match = view.root.findAllByType('button').find((item) => nodeText(item) === label);
    assert.ok(match, `找不到按钮「${label}」`);
    return match;
  };
  const click = async (node) => {
    assert.ok(node && !node.props.disabled);
    await act(async () => { node.props.onClick(); });
  };
  const clickTool = async (name) => {
    let card = view.root.findAllByType('h4').find((item) => nodeText(item) === name);
    assert.ok(card, `找不到工具「${name}」`);
    while (!card.props.onClick) card = card.parent;
    await click(card);
  };
  if (path === '/agents/new') {
    await act(async () => {
      view.root.findByType('input').props.onChange({ target: { value: '助手' } });
      view.root.findByType('textarea').props.onChange({ target: { value: '测试配置' } });
    });
    await click(view.root.findAllByType('button').find((item) => nodeText(item).startsWith('○')));
    await click(button('下一步：工具'));
  } else {
    await click(button('TOOLS.md'));
  }
  const save = async () => {
    if (path === '/agents/new') {
      await click(button('下一步：预览'));
      await click(button('创建 Agent'));
    } else {
      await click(button('保存'));
    }
  };
  return {
    clickButton: (label) => click(button(label)), clickTool, save, submitted,
    visibleTools: () => view.root.findAllByType('h4').map(nodeText),
    text: () => nodeText(view.root),
  };
}

test('创建时按类别选择，未知分类可点击，取消全选只作用于当前分类', async (t) => {
  const page = await mount(t, '/agents/new');
  assert.match(page.text(), /选择工具/);
  await page.clickButton('custom');
  assert.deepEqual(page.visibleTools(), ['probe']);
  await page.clickTool('probe');
  await page.clickButton('文件操作');
  assert.deepEqual(page.visibleTools(), ['read', 'write']);
  await page.clickButton('全选');
  await page.clickButton('全选');
  assert.match(page.text(), /已选择 3 个工具/);
  await page.clickButton('取消全选');
  await page.clickTool('write');
  await page.save();
  assert.deepEqual(page.submitted, ['# 工具配置\n\n## 已启用工具\n\n- probe\n- write']);
});

test('编辑时只读取旧文件的已启用节，保存时保留目录外的工具和原顺序', async (t) => {
  const old = '# 配置\n## 说明\n- ignored\n## 已启用工具\n- retired\n- lookup\n## 备注\n- ignored';
  const page = await mount(t, '/agents/a/edit', old);
  assert.match(page.text(), /已选择 2 个工具/);
  assert.ok(page.text().includes(`${old.length} / 50000`));
  await page.clickButton('文件操作');
  await page.clickButton('全选');
  await page.clickTool('read');
  await page.save();
  assert.deepEqual(page.submitted, ['# 工具配置\n\n## 已启用工具\n\n- retired\n- lookup\n- write']);
});

for (const path of ['/agents/new', '/agents/a/edit']) {
  test(`${path} 取消全部工具后提交空字符串`, async (t) => {
    const page = await mount(t, path, '# 工具配置\n\n## 已启用工具\n\n- read');
    await page.clickButton('全选');
    await page.clickButton('取消全选');
    await page.save();
    assert.deepEqual(page.submitted, ['']);
  });
  test(`${path} 未加载完及请求失败时显示目录状态`, async (t) => {
    let rejectCatalog;
    const pending = new Promise((_, reject) => { rejectCatalog = reject; });
    const page = await mount(t, path, '', () => pending);
    assert.match(page.text(), /加载工具列表/);
    assert.doesNotMatch(page.text(), /已选择 \d+ 个工具/);
    assert.doesNotMatch(page.text(), /选择工具|\/ 50000/);
    await act(async () => { rejectCatalog(new Error('目录不可用')); });
    assert.match(page.text(), /目录不可用/);
    assert.doesNotMatch(page.text(), /已选择 \d+ 个工具/);
    assert.doesNotMatch(page.text(), /选择工具|\/ 50000/);
  });
}
