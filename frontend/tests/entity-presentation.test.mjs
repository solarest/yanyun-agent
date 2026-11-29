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
    '/teams': 'TeamManagementPage', '/teams/:id': 'TeamDetailPage', '/teams/:id/execute': 'TeamExecutionPage',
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

test('团队列表把 FastAPI 校验消息显示为文字', async (t) => {
  const detail = [
    { loc: ['query', 'page'], msg: 'Input should be greater than or equal to 1', type: 'greater_than_equal' },
    { loc: ['query', 'page_size'], msg: 'Input should be a valid integer', type: 'int_parsing' },
  ];
  t.mock.method(teamApi, 'list', async () => { throw { response: { data: { detail } } }; });
  const view = await mount(t, '/teams');
  assert.ok(view.find(node => node.children.join('') === detail.map(issue => issue.msg).join(' / ')));
});

test('任务查询保留服务端消息、动作提示和原始异常', async (t) => {
  const { taskApi } = await vite.ssrLoadModule('/src/infrastructure/api/taskApi.ts');
  const { useTaskService } = await vite.ssrLoadModule('/src/application/services/useTaskService.ts');
  let controller;
  function View() {
    controller = useTaskService();
    return createElement('p', null, controller.error);
  }
  let thrown;
  t.mock.method(taskApi, 'getTask', async () => { throw thrown; });
  let view;
  await act(async () => { view = create(createElement(View)); });
  t.after(() => act(async () => view.unmount()));
  for (const [error, expected] of [
    [{ response: { data: { detail: { error: { code: 'TASK_NOT_FOUND', message: '任务不存在' } } } } }, '任务不存在'],
    [{ response: { data: { detail: { error: { code: 'TASK_NOT_FOUND' } } } } }, '获取任务详情失败'],
    [Error('offline'), '获取任务详情失败'],
  ]) {
    thrown = error;
    await act(async () => {
      await assert.rejects(controller.fetchTask('missing'), actual => actual === thrown);
    });
    assert.equal(view.root.findByType('p').children.join(''), expected);
  }
});

test('API 错误兼容纯文本、旧 Skill 响应与无响应的网络异常', async () => {
  const { apiErrorMessage } = await vite.ssrLoadModule('/src/infrastructure/api/client.ts');
  const wrap = data => ({ response: { data } });
  for (const [error, expected] of [
    [wrap({ detail: 'Team not found' }), 'Team not found'],
    [wrap({ error: { message: 'invalid ZIP' } }), 'invalid ZIP'],
    [wrap({ detail: [{ msg: 'required', input: 'private' }, {}] }), 'required'],
    [wrap({ detail: { error: { message: [] } } }), '操作失败'],
    [wrap({ detail: null }), '操作失败'],
    [null, '操作失败'],
  ]) assert.equal(apiErrorMessage(error, '操作失败'), expected);
  assert.equal(apiErrorMessage(Error('offline'), '操作失败', { showClientMessage: true }), 'offline');
});

test('团队组长和成员在各自的事件流审批，切换标签保留回执', async (t) => {
  const sources = [];
  class Source extends EventTarget {
    constructor(url) { super(); this.url = url; sources.push(this); }
    close() {}
  }
  t.mock.method(teamApi, 'get', async () => ({
    id: 'unit', name: 'Unit', members: [
      { agent_id: 'leader-agent', agent_name: '组长', role: 'leader' },
      { agent_id: 'member-agent', agent_name: '成员', role: 'member' },
    ],
  }));
  let finishFollowUp;
  t.mock.method(teamApi, 'execute', async (_id, { goal }) => {
    if (goal === '核对备注') return { execution_id: 'leader-task', session_id: 'session' };
    return new Promise(resolve => { finishFollowUp = resolve; });
  });
  const { apiClient } = await vite.ssrLoadModule('/src/infrastructure/api/client.ts');
  const post = t.mock.method(apiClient, 'post', async () => ({ status: 200 }));
  const original = Object.getOwnPropertyDescriptor(globalThis, 'EventSource');
  Object.defineProperty(globalThis, 'EventSource', { configurable: true, value: Source });
  t.after(() => {
    if (original) Object.defineProperty(globalThis, 'EventSource', original);
    else delete globalThis.EventSource;
  });
  const root = await mount(t, '/teams/unit/execute');
  const byLabel = label => root.find(node => node.type === 'button' && node.children.includes(label));
  const click = label => act(async () => byLabel(label).props.onClick());
  const goal = root.findByType('textarea');
  await act(async () => goal.props.onChange({ target: { value: '核对备注' } }));
  await click('开始执行');
  let serial = 0;
  async function emit(source, name, data) {
    await act(async () => source.dispatchEvent(new MessageEvent(name.replaceAll(':', '-'), {
      data: JSON.stringify({ id: String(++serial), event_type: name, data }),
    })));
  }
  const leader = sources[0];
  await emit(leader, 'team:task:assigned', { agent_id: 'member-agent', task_id: 'member-task', description: '核对备注' });
  const member = sources[1];
  assert.deepEqual(sources.map(s => s.url), ['/api/tasks/leader-task/stream', '/api/tasks/member-task/stream']);
  for (const [source, taskId] of [[leader, 'leader-task'], [member, 'member-task']]) {
    await emit(source, 'tool:confirmation_required', { taskId, toolCallId: 'shared', command: taskId, riskReason: '需要本人确认' });
  }
  await click('拒绝');
  // 同一成员的第二次分配可以在第一项待确认时先抵达，服务端按成员排队。
  await emit(leader, 'team:task:assigned', { agent_id: 'member-agent', task_id: 'next-task', description: '第二份备注' });
  const queued = sources[2];
  await click('成员');
  assert.equal(byLabel('拒绝').props.disabled, false);
  await click('拒绝');
  await emit(member, 'task:completed', { taskId: 'member-task' });
  await emit(queued, 'tool:confirmation_required', { taskId: 'next-task', toolCallId: 'shared', command: '第二份', riskReason: '需要本人确认' });
  await emit(leader, 'team:task:reported', { agent_id: 'member-agent', task_id: 'member-task', status: 'completed' });
  assert.equal(byLabel('拒绝').props.disabled, false);
  await click('拒绝');
  await click('组长');
  assert.ok(root.find(node => node.type === 'span' && node.children.join('') === '已确认：拒绝'));
  assert.deepEqual(post.mock.calls.map(c => c.arguments), ['leader-task', 'member-task', 'next-task'].map(id =>
    [`/tasks/${id}/approvals`, { toolCallId: 'shared', decision: 'deny', sub_task_id: id }]));
  await emit(leader, 'tool:confirmation_required', { taskId: 'leader-task', toolCallId: 'old', command: '旧备注' });
  await emit(leader, 'team:execution:completed', { taskId: 'leader-task', result: '已结束' });
  assert.equal(byLabel('拒绝').props.disabled, true);
  const followUp = root.findByProps({ placeholder: '继续追问...' });
  await act(async () => followUp.props.onChange({ target: { value: '另一份备注', style: {}, scrollHeight: 20 } }));
  act(() => { byLabel('发送').props.onClick(); });
  assert.equal(byLabel('拒绝').props.disabled, true);
  await act(async () => finishFollowUp({ execution_id: 'follow-up', session_id: 'session' }));
  assert.equal(byLabel('拒绝').props.disabled, true);
});
