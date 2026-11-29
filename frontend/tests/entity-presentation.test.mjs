import assert from 'node:assert/strict';
import { after, before, test } from 'node:test';
import { createElement } from 'react';
import renderer from 'react-test-renderer';
import { createServer } from 'vite';

const { act, create } = renderer;
let vite, router, agentApi, teamApi;
const pages = {};
before(async () => {
  vite = await createServer({
    server: { middlewareMode: true, ws: false, watch: null },
    ssr: { noExternal: ['react-router-dom', 'react-router'], resolve: { conditions: ['module', 'import'] } },
    optimizeDeps: { noDiscovery: true },
  });
  router = await vite.ssrLoadModule('react-router-dom');
  for (const [path, name] of Object.entries({
    '/agents': 'AgentManagementPage', '/agents/new': 'AgentEditPage',
    '/teams': 'TeamManagementPage', '/teams/:id': 'TeamDetailPage',
  })) {
    pages[path] = (await vite.ssrLoadModule(`/src/presentation/pages/${name}.tsx`))[name];
  }
  ({ agentApi } = await vite.ssrLoadModule('/src/infrastructure/api/agentApi.ts'));
  ({ teamApi } = await vite.ssrLoadModule('/src/infrastructure/api/teamApi.ts'));
});
after(() => vite?.close());

async function mount(t, path) {
  const { MemoryRouter, Routes, Route } = router;
  let view;
  await act(async () => {
    view = create(createElement(MemoryRouter, { initialEntries: [path] },
      createElement(Routes, null, Object.entries(pages).map(([route, page]) =>
        createElement(Route, { key: route, path: route, element: createElement(page) })))));
  });
  t.after(() => act(async () => view.unmount()));
  return view.root;
}

test('Agent 与 Team 列表保留名称首字和各自的 12/8 色映射', async (t) => {
  const rows = ['l', '龙', '😀', ''].map((name, i) => ({
    id: String(i), name, vibes: [], member_count: 0, status: 'idle', created_at: '2026-01-01',
  }));
  t.mock.method(agentApi, 'list', async () => ({ data: rows, total: rows.length }));
  t.mock.method(teamApi, 'list', async () => ({ teams: rows, total: rows.length }));
  for (const [path, colors] of [
    ['/agents', ['#6366f1', '#a855f7', '#8b5cf6', '#6366f1']],
    ['/teams', ['#f97316', '#8b5cf6', '#eab308', '#6366f1']],
  ]) {
    const root = await mount(t, path);
    const avatars = root.findAll(node => node.type === 'div' && node.props.style?.backgroundColor);
    assert.deepEqual(avatars.map(node => node.props.style.backgroundColor), colors);
    assert.deepEqual(avatars.map(node => node.children.join('')), ['L', '龙', '\ud83d', '']);
    for (const avatar of avatars) assert.match(avatar.props.className, /h-12 w-12/);
  }
});

test('创建预览可独立选用十种颜色，空名保留问号', async (t) => {
  const root = await mount(t, '/agents/new');
  const choices = root.findAll(node => node.type === 'button' && node.props['aria-label']?.startsWith('Choose avatar color '));
  assert.deepEqual(choices.map(node => node.props['aria-label'].split(' ').at(-1)), [
    '#6366f1', '#8b5cf6', '#ec4899', '#f43f5e', '#f97316',
    '#eab308', '#22c55e', '#06b6d4', '#3b82f6', '#14b8a6',
  ]);
  const preview = () => root.find(node => node.type === 'div' && node.props.className?.includes('h-20 w-20') && !!node.props.style);
  assert.equal(preview().children[0], '?');
  assert.equal(preview().props.style.backgroundColor, '#6366f1');
  await act(async () => choices.at(-1).props.onClick());
  await act(async () => root.findByType('input').props.onChange({ target: { value: 'blue' } }));
  assert.equal(preview().children[0], 'B');
  assert.equal(preview().props.style.backgroundColor, '#14b8a6');
});

test('团队列表和详情显示同一状态标签，列表保留各状态颜色及未知值回退', async (t) => {
  const statuses = [
    ['idle', '空闲', 'bg-gray-100 text-gray-600'], ['planning', '规划中', 'bg-blue-100 text-blue-700'],
    ['executing', '执行中', 'bg-yellow-100 text-yellow-700'], ['completed', '已完成', 'bg-green-100 text-green-700'],
    ['failed', '失败', 'bg-red-100 text-red-700'], ['queued', 'queued', 'bg-gray-100 text-gray-600'],
  ];
  const teams = statuses.map(([status]) => ({
    id: status, name: 'Team', status, members: [], member_count: 0, created_at: '2026-01-01',
  }));
  t.mock.method(teamApi, 'list', async () => ({ teams, total: teams.length }));
  t.mock.method(teamApi, 'get', async id => teams.find(team => team.id === id));
  const list = await mount(t, '/teams');
  for (const [status, label, colors] of statuses) {
    const badge = list.find(node => node.type === 'span' && node.children[0] === label);
    assert.ok(badge.props.className.endsWith(colors));
    const detail = await mount(t, `/teams/${status}`);
    assert.ok(detail.find(node => node.type === 'span' && node.children.join('') === `状态: ${label}`));
  }
});
