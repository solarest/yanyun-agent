import assert from 'node:assert/strict';
import { after, before, test } from 'node:test';
import { createElement } from 'react';
import renderer from 'react-test-renderer';
import { createServer } from 'vite';

const { act, create } = renderer;
let vite, router, AgentSessionPage, MessageList, agentApi, sessionApi, skillApi;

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
  ({ AgentSessionPage } = await vite.ssrLoadModule('/src/presentation/pages/AgentSessionPage.tsx'));
  ({ MessageList } = await vite.ssrLoadModule('/src/presentation/components/chat/MessageList.tsx'));
  ({ agentApi } = await vite.ssrLoadModule('/src/infrastructure/api/agentApi.ts'));
  ({ sessionApi } = await vite.ssrLoadModule('/src/infrastructure/api/sessionApi.ts'));
  ({ skillApi } = await vite.ssrLoadModule('/src/infrastructure/api/skillApi.ts'));
});
after(() => vite?.close());

const now = Date.parse('2026-01-01T00:00:00Z');
const sessions = ['first', 'second'].map(id => ({
  id, title: id, agent_id: 'agent', status: 'active', message_count: 1,
  created_at: new Date(now).toISOString(), updated_at: null, last_message_preview: '',
}));
const message = (id, taskId = null) => ({
  id, session_id: 'second', task_id: taskId, role: 'assistant', content: id,
  status: 'completed', tool_calls: [], tool_results: [], error: null, cost: {},
  created_at: new Date(now).toISOString(),
});
const remembered = { agentId: 'agent', sessionId: 'second', taskId: 'remembered' };
const emptyTasks = async () => ({ tasks: [] });
const offline = async () => { throw Error('offline'); };

async function mount(t, { stored, active = emptyTasks, history = [] } = {}) {
  const storage = new Map();
  if (stored !== undefined) storage.set('activeTaskState', typeof stored === 'string' ? stored : JSON.stringify(stored));
  const sources = [];
  class Source extends EventTarget {
    constructor(url) {
      super();
      this.url = url;
      this.closed = false;
      sources.push(this);
    }
    close() { this.closed = true; }
  }
  const globals = {
    window: { location: { origin: 'http://chat.test' } },
    document: new EventTarget(),
    localStorage: {
      getItem: key => storage.get(key) ?? null,
      setItem: (key, value) => storage.set(key, value),
      removeItem: key => storage.delete(key),
    },
    EventSource: Source,
  };
  const original = {};
  for (const [name, value] of Object.entries(globals)) {
    original[name] = Object.getOwnPropertyDescriptor(globalThis, name);
    Object.defineProperty(globalThis, name, { configurable: true, value });
  }
  const views = [];
  t.after(async () => {
    await act(async () => { for (const view of views) view.unmount(); });
    for (const [name, descriptor] of Object.entries(original)) {
      if (descriptor) Object.defineProperty(globalThis, name, descriptor);
      else delete globalThis[name];
    }
  });
  t.mock.timers.enable({ apis: ['Date', 'setTimeout', 'setInterval'], now });
  t.mock.method(console, 'log', () => {});
  if (active === offline) t.mock.method(console, 'warn', () => {});
  t.mock.method(agentApi, 'get', async id => ({ id, name: 'Agent' }));
  t.mock.method(skillApi, 'listEnabled', async () => ({ data: [] }));
  t.mock.method(sessionApi, 'listSessions', async () => ({ data: sessions, total: sessions.length }));
  const details = t.mock.method(sessionApi, 'getSessionDetail', async (_agent, id) => ({
    session: sessions.find(s => s.id === id), messages: history.map(m => ({ ...m, session_id: id })),
  }));
  const queries = t.mock.method(sessionApi, 'getActiveTasks', active);
  const { MemoryRouter, Route, Routes } = router;
  let eventId = 0;
  async function openTab(agentId = 'agent') {
    let view;
    await act(async () => {
      view = create(createElement(MemoryRouter, { initialEntries: [`/agents/${agentId}/chat`] },
        createElement(Routes, null,
          createElement(Route, { path: '/agents/:id/chat', element: createElement(AgentSessionPage) }))));
    });
    views.push(view);
    return {
      sources, details, queries, root: view.root,
      stored: () => JSON.parse(storage.get('activeTaskState') ?? 'null'),
      messages: () => view.root.findByType(MessageList).props.messages,
      unmount: () => act(async () => view.unmount()),
      select: async (id) => {
        const title = view.root.find(node => node.type === 'div' && node.children[0] === id);
        await act(async () => title.parent.props.onClick());
      },
      click: async (name) => {
        const button = view.root.find(node => node.type === 'button' && node.children[0] === name);
        await act(async () => button.props.onClick());
      },
      type: async (value) => {
        await act(async () => view.root.findByType('textarea').props.onChange({ target: { value } }));
      },
      emit: async (type, data, source = sources.at(-1)) => {
        await act(async () => source.dispatchEvent(new MessageEvent(type.replaceAll(':', '-'), {
          data: JSON.stringify({ id: String(++eventId), event_type: type, data }),
        })));
      },
    };
  }
  return { ...await openTab(), openTab };
}

test('聊天审批等待服务端确认，失败后可在同一卡片重试', async (t) => {
  const page = await mount(t, {
    stored: remembered, active: async () => ({ tasks: [{ task_id: 'active' }] }),
  });
  const { approvalApi } = await vite.ssrLoadModule('/src/infrastructure/api/approvals.ts');
  const requests = [];
  t.mock.method(approvalApi, 'postApproval', (...args) => new Promise((resolve, reject) => {
    requests.push({ args, resolve, reject });
  }));
  const tool = { toolName: 'review_note', toolCallId: 'card', input: { command: '查看备注' } };
  await page.emit('tool:call', tool);
  await page.emit('tool:confirmation_required', { ...tool, riskReason: '需要确认' });

  const decisionButtons = () => page.root.findAllByType('button').filter(
    button => ['本次允许', '全部允许', '拒绝'].includes(button.children[0]),
  );
  const deny = () => decisionButtons().find(button => button.children[0] === '拒绝');
  act(() => { deny().props.onClick(); });
  assert.equal(decisionButtons().length, 3);
  assert.ok(decisionButtons().every(button => button.props.disabled));
  await act(async () => requests[0].reject({
    response: { status: 404, data: { detail: { error: { message: '审批暂未就绪' } } } },
  }));
  assert.equal(page.root.findByProps({ role: 'alert' }).children.join(''), '审批暂未就绪');
  assert.ok(decisionButtons().every(button => !button.props.disabled));
  act(() => { deny().props.onClick(); });
  await page.emit('tool:result', { ...tool, status: 'error', error: '用户拒绝' });
  const saved = { ...message('saved', 'active'), content: '已处理', segments: [
    { type: 'tool', content: 'review_note', toolCallId: 'card', toolStatus: 'error', toolResult: '用户拒绝' },
  ] };
  await page.emit('session:message:saved', { taskId: 'active', message: saved });
  await page.emit('task:completed', { taskId: 'active', result: '已处理' });
  assert.deepEqual(page.messages().map(m => m.id), ['saved']);
  await act(async () => requests[1].resolve({ status: 200 }));
  assert.deepEqual(requests.map(request => request.args), [
    ['active', 'card', 'deny', 'active'], ['active', 'card', 'deny', 'active'],
  ]);
  assert.equal(decisionButtons().length, 0);
  assert.equal(page.root.findAllByProps({ role: 'alert' }).length, 0);
  assert.equal(page.root.findAll(node => node.type === 'span' && node.children.join('') === '已确认：拒绝').length, 1);
});

test('嵌入的子任务按卡片来源确认，同名的另一张卡仍可操作', async (t) => {
  const page = await mount(t, {
    stored: remembered, active: async () => ({ tasks: [{ task_id: 'active' }] }),
  });
  const { apiClient } = await vite.ssrLoadModule('/src/infrastructure/api/client.ts');
  const post = t.mock.method(apiClient, 'post', async () => ({ status: 200 }));
  for (const child of ['first-child', 'second-child']) {
    await page.emit('sub_agent:started', { sub_task_id: child, description: child });
    const scope = { taskId: 'active', sub_task_id: child, toolCallId: 'shared' };
    await page.emit('tool:call', { ...scope, toolName: 'review_note', input: { command: '草稿' } });
    await page.emit('tool:confirmation_required', { ...scope, command: '核对 ' + child, riskReason: '需本人确认' });
    await page.emit('tool:result', { ...scope, toolName: 'review_note', status: 'error', metadata: { confirmation_required: true } });
  }
  const childButton = id => page.root.find(node => node.type === 'button' &&
    node.findAll(n => n.type === 'span' && n.children.includes(id)).length > 0);
  const toggle = id => act(async () => childButton(id).props.onClick());
  const deny = () => page.root.findAll(node => node.type === 'button' && node.children[0] === '拒绝');
  assert.deepEqual(page.root.findAll(node => node.type === 'span' && node.children.includes('待确认')).length, 2);
  await toggle('first-child');
  assert.ok(page.root.find(node => node.type === 'div' && node.children[0] === '核对 first-child'));
  await act(async () => deny()[0].props.onClick());
  await toggle('first-child');
  await toggle('first-child');
  assert.equal(deny().length, 0);
  assert.ok(page.root.find(node => node.type === 'span' && node.children.join('') === '已确认：拒绝'));
  await toggle('second-child');
  assert.equal(deny().length, 1);
  await act(async () => deny()[0].props.onClick());
  assert.deepEqual(post.mock.calls.map(call => call.arguments), ['first-child', 'second-child'].map(id => [
    '/tasks/active/approvals', { toolCallId: 'shared', decision: 'deny', sub_task_id: id },
  ]));
});

test('独立确认事件可生成卡片，实际工具结果和历史终态都停止交互', async (t) => {
  const page = await mount(t, { stored: remembered, active: async () => ({ tasks: [{ task_id: 'active' }] }) });
  const offer = { taskId: 'active', toolCallId: 'receipt', command: '核对备注', riskReason: '需要确认' };
  await page.emit('tool:confirmation_required', { ...offer, toolCallId: '' });
  const deny = () => page.root.findAll(node => node.type === 'button' && node.children[0] === '拒绝' && !node.props.disabled);
  assert.equal(deny().length, 0);
  await page.emit('tool:confirmation_required', offer);
  await page.emit('tool:confirmation_required', offer);
  assert.equal(deny().length, 1);
  await page.emit('tool:result', { ...offer, toolName: 'review_note', status: 'success', output: '完成' });
  assert.equal(deny().length, 0);
  await page.emit('tool:confirmation_required', { ...offer, toolCallId: 'at-end' });
  assert.equal(deny().length, 1);
  await page.emit('task:completed', {});
  assert.equal(deny().length, 0);
});

test('刷新恢复所选会话并采用服务端最新任务，单条 SSE 连接分流子任务并用已保存消息替换主占位', async (t) => {
  const child = { ...message('previous-child'), meta: { isSubAgent: true }, content: '已保存的子消息' };
  const page = await mount(t, {
    stored: { ...remembered, timestamp: 1 }, history: [message('previous'), child],
    active: async () => ({ tasks: [{ task_id: 'active' }, { task_id: 'older' }] }),
  });
  assert.deepEqual(page.details.mock.calls.map(c => c.arguments), [['agent', 'second']]);
  assert.deepEqual(page.sources.map(s => s.url), ['http://chat.test/api/tasks/active/stream']);
  assert.deepEqual(page.messages().map(m => m.id), ['previous', 'previous-child', 'streaming-active']);
  assert.deepEqual(page.stored(), { ...remembered, taskId: 'active', timestamp: now });
  await act(async () => t.mock.timers.tick(30_000));
  assert.equal(page.stored().timestamp, now + 30_000);
  await page.emit('sub_agent:started', { sub_task_id: child.id });
  await page.emit('llm:chunk', { sub_task_id: child.id, text: '历史片段' });
  assert.deepEqual(page.messages()[1], child);
  await page.emit('thinking:chunk', { text: 'plan' });
  await page.emit('llm:chunk', { text: 'main ' });
  await page.emit('sub_agent:started', { sub_task_id: 'child', description: '子任务' });
  await page.emit('llm:chunk', { sub_task_id: 'child', text: 'child answer' });
  await page.emit('sub_agent:started', { sub_task_id: 'child' });
  await page.emit('sub_agent:completed', { sub_task_id: 'child', result: 'alternative' });
  await page.emit('llm:chunk', { text: 'answer' });
  const [, , parent, sub] = page.messages();
  assert.deepEqual(parent.segments, [{ type: 'thinking', content: 'plan' }, { type: 'text', content: 'main answer' }]);
  assert.equal(parent.content, 'main answer');
  assert.equal(sub.content, 'child answer');
  assert.equal(sub.status, 'completed');
  assert.equal(page.sources.length, 1);
  const saved = { ...message('persisted', 'active'), segments: [{ type: 'text', content: 'backend' }] };
  await page.emit('session:message:saved', { message: saved });
  assert.deepEqual(page.messages().map(m => m.id), ['previous', child.id, saved.id, sub.id]);
  assert.deepEqual(page.messages()[2], saved);
  await page.emit('task:completed', {});
  assert.equal(page.sources[0].closed, true);
  assert.equal(page.stored(), null);
});

test('API 不可用时允许无时间戳的旧记录，仅恢复同一 Agent 和会话', async (t) => {
  const page = await mount(t, { stored: remembered, active: offline });
  assert.deepEqual(page.sources.map(s => s.url), ['http://chat.test/api/tasks/remembered/stream']);
  await page.select('first');
  assert.deepEqual(page.queries.mock.calls.map(c => c.arguments), [['agent', 'second'], ['agent', 'first']]);
  assert.equal(page.sources[0].closed, true);
  assert.equal(page.sources.length, 1);
});

for (const [label, stored] of [['其他 Agent', { ...remembered, agentId: 'other' }], ['未知会话', { ...remembered, sessionId: 'gone' }], ['损坏记录', '{']]) {
  test(`刷新跳过${label}，选择会话后仍可使用`, async (t) => {
    const page = await mount(t, { stored, active: offline });
    assert.equal(page.details.mock.callCount(), 0);
    await page.select('second');
    assert.equal(page.sources.length, 0);
  });
}

for (const [taskId, replayId] of [['historical', 'historical'], [null, 'remembered']]) {
  test(`API 返回空列表时保持空闲，手动回放使用 ${replayId} 并替换最后一条助手消息`, async (t) => {
    const page = await mount(t, { stored: remembered, history: [message('old', taskId)] });
    await page.select('first');
    assert.equal(page.sources.length, 0);
    await page.click('重新播放');
    assert.deepEqual(page.sources.map(s => s.url), [`http://chat.test/api/tasks/${replayId}/stream`]);
    assert.deepEqual(page.messages().map(m => [m.id, m.session_id]), [[`streaming-${replayId}`, 'first']]);
    assert.equal(page.queries.mock.callCount(), 2);
    await page.emit('task:completed', {});
    assert.deepEqual(page.stored(), { ...remembered, sessionId: 'first', taskId: replayId, timestamp: now });
  });
}

test('从空白聊天发送首条消息时保存新会话，主任务失败时清理恢复记录', async (t) => {
  t.mock.method(sessionApi, 'createSession', async () => ({ ...sessions[0], id: 'created' }));
  const send = t.mock.method(sessionApi, 'sendMessage', async () => ({
    task_id: 'new', user_message: { ...message('question'), role: 'user', session_id: 'created' },
  }));
  const page = await mount(t);
  await page.type('question');
  await page.click('Send');
  assert.deepEqual(send.mock.calls[0].arguments, ['agent', 'created', { content: 'question' }]);
  assert.deepEqual(page.stored(), { agentId: 'agent', sessionId: 'created', taskId: 'new', timestamp: now });
  assert.deepEqual(page.messages().map(m => m.id), ['question', 'streaming-new']);
  await page.emit('sub_agent:started', { sub_task_id: 'first-child' });
  assert.equal(page.messages().find(m => m.id === 'first-child')?.session_id, 'created');
  await page.emit('task:failed', { error: 'failed' });
  assert.equal(page.messages().find(m => m.id === 'streaming-new').error, 'failed');
  assert.equal(page.stored(), null);
});

for (const action of ['切换会话', '卸载页面']) {
  test(`${action}后，迟到的旧会话查询不会重新连接或改写恢复记录`, async (t) => {
    let finish;
    const pending = new Promise(resolve => { finish = resolve; });
    const active = (_agent, id) => id === 'second' ? pending : emptyTasks();
    const page = await mount(t, { stored: remembered, active });
    assert.deepEqual(page.queries.mock.calls.map(c => c.arguments), [['agent', 'second']]);
    if (action === '切换会话') await page.select('first');
    else await page.unmount();
    await act(async () => finish({ tasks: [{ task_id: 'stale' }] }));
    assert.equal(page.sources.length, 0);
    assert.deepEqual(page.stored(), remembered);
  });
}

for (const [field, peer, terminal] of [
  ['taskId', { ...remembered, taskId: 'peer-task' }, 'task:completed'],
  ['sessionId', { ...remembered, sessionId: 'first' }, 'task:failed'],
  ['agentId', { ...remembered, agentId: 'peer-agent' }, 'task:cancelled'],
]) {
  test(`共享存储时，旧标签页的心跳和终态保留另一个 ${field} 的恢复记录`, async (t) => {
    let activeId = remembered.taskId;
    const oldTab = await mount(t, {
      stored: remembered, active: async () => ({ tasks: [{ task_id: activeId }] }),
    });
    const oldSource = oldTab.sources[0];
    await act(async () => t.mock.timers.tick(1_000));
    activeId = peer.taskId;
    const newTab = await oldTab.openTab(peer.agentId);
    if (peer.agentId !== remembered.agentId || peer.sessionId !== remembered.sessionId) {
      await newTab.select(peer.sessionId);
    }
    const expected = { ...peer, timestamp: now + 1_000 };
    assert.deepEqual(newTab.stored(), expected);
    const newSource = newTab.sources.at(-1);
    assert.notEqual(oldSource, newSource);

    await act(async () => t.mock.timers.tick(29_000));
    const afterOldHeartbeat = newTab.stored();
    await oldTab.emit(terminal, {}, oldSource);
    assert.equal(oldSource.closed, true);
    const afterOldTerminal = newTab.stored();
    await act(async () => t.mock.timers.tick(1_000));
    assert.deepEqual([afterOldHeartbeat, afterOldTerminal, newTab.stored()], [
      expected, expected, { ...peer, timestamp: now + 31_000 },
    ]);
    await newTab.emit('task:completed', {}, newSource);
    assert.equal(newTab.stored(), null);
  });
}

test('切换到空闲会话时保留原有恢复记录并停止旧连接的心跳', async (t) => {
  const active = async (_agent, id) => ({ tasks: id === 'second' ? [{ task_id: 'active' }] : [] });
  const page = await mount(t, { stored: remembered, active });
  const saved = page.stored();
  await page.select('first');
  assert.equal(page.sources[0].closed, true);
  await act(async () => t.mock.timers.tick(30_000));
  assert.deepEqual(page.stored(), saved);
});
