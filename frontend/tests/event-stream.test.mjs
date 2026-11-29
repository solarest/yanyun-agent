import assert from 'node:assert/strict';
import { execFileSync } from 'node:child_process';
import { after, before, test } from 'node:test';
import { fileURLToPath } from 'node:url';
import { createServer } from 'vite';

let vite;
let AgentEventStream;
let serverEventNames;
before(async () => {
  vite = await createServer({
    root: fileURLToPath(new URL('..', import.meta.url)),
    server: { middlewareMode: true, ws: false, watch: null },
    optimizeDeps: { noDiscovery: true },
  });
  ({ AgentEventStream } = await vite.ssrLoadModule('/src/infrastructure/api/eventStream.ts'));
  ({ SERVER_EVENT_NAMES: serverEventNames } = await vite.ssrLoadModule('/src/domain/entities/serverEventNames.ts'));
});
after(() => vite?.close());

function mockEventSource(t) {
  const connections = [];
  const original = globalThis.EventSource;
  class TestEventSource extends EventTarget {
    static CLOSED = 2;
    readyState = 1;
    subscribed = [];
    constructor() {
      super();
      connections.push(this);
    }
    addEventListener(name, listener, options) {
      this.subscribed.push(name);
      super.addEventListener(name, listener, options);
    }
    close() {
      this.readyState = TestEventSource.CLOSED;
    }
    fail() {
      this.close();
      this.dispatchEvent(new Event('error'));
    }
    send(wireName, id, data, eventType) {
      this.dispatchEvent(new MessageEvent(wireName, {
        data: JSON.stringify({ id: String(id), event_type: eventType, data }),
      }));
    }
  }
  globalThis.EventSource = TestEventSource;
  t.after(() => { globalThis.EventSource = original; });
  return connections;
}

test('订阅后端枚举的所有 wire 事件，并继续分发预留的 stuck:detected', (t) => {
  const syncScript = fileURLToPath(new URL('../scripts/sync_sse_events.py', import.meta.url));
  execFileSync('python3', [syncScript, '--check']);
  const names = [...serverEventNames, 'stuck:detected'];
  const connections = mockEventSource(t);
  const stream = new AgentEventStream('', 'task-1');
  const received = [];
  for (const name of names) {
    stream.on(name, (payload) => received.push([name, payload]));
  }
  stream.connect();
  const wireNames = names.map((name) => name.replace(/:/g, '-'));
  assert.deepEqual([...connections[0].subscribed].sort(), [...wireNames, 'error'].sort());
  const expected = [];
  for (const [index, name] of names.entries()) {
    const payload = { taskId: 'task-1', index };
    expected.push([name, payload]);
    connections[0].send(wireNames[index], index, payload);
  }
  assert.deepEqual(received, expected);
  stream.disconnect();
});

function mockTimers(t) {
  const waiting = [];
  t.mock.method(globalThis, 'setTimeout', (run, delay) => {
    const timer = { run, delay };
    waiting.push(timer);
    return timer;
  });
  t.mock.method(globalThis, 'clearTimeout', (timer) => {
    const index = waiting.indexOf(timer);
    if (index >= 0) waiting.splice(index, 1);
  });
  return {
    delays: () => waiting.map((timer) => timer.delay),
    tick(expectedDelay) {
      const timer = waiting.shift();
      assert.ok(timer);
      assert.equal(timer.delay, expectedDelay);
      timer.run();
    },
  };
}

test('回放按接收顺序派发，重复序号不占队列，未处理事件仍占据一个播放间隔', (t) => {
  const connections = mockEventSource(t);
  const clock = mockTimers(t);
  const stream = new AgentEventStream('', 'task-1');
  const received = [];
  stream.on('llm:chunk', (data) => received.push(data.text));
  stream.on('team:task:assigned', (data) => received.push(data.description));
  stream.enableReplayMode(30);
  stream.connect();
  const source = connections[0];
  source.send('llm-chunk', 1, { text: 'first' }, 'llm:chunk');
  source.send('llm-chunk', 1, { text: 'duplicate' }, 'llm:chunk');
  source.send('step-parallel_group_started', 2, { step_ids: [1] });
  source.send('team-task-assigned', 3, { description: 'last' }, 'team-task-assigned');
  assert.deepEqual(received, ['first']);
  clock.tick(30);
  assert.deepEqual(received, ['first']);
  clock.tick(30);
  assert.deepEqual(received, ['first', 'last']);
  clock.tick(30);
  assert.deepEqual(clock.delays(), []);
  stream.disconnect();
});

test('disconnect 清除等待中的手动重连，旧连接的错误无法再次安排重连', (t) => {
  t.mock.method(console, 'warn', () => {});
  const sources = mockEventSource(t);
  const clock = mockTimers(t);
  const stream = new AgentEventStream('', 'task-1');
  stream.connect();
  sources[0].fail();
  assert.deepEqual(clock.delays(), [2000]);
  stream.disconnect();
  sources[0].fail();
  assert.deepEqual(clock.delays(), []);
  assert.equal(sources.length, 1);
});

test('显式 connect 取代待重连，保留已接收的回放队列和去重记录', (t) => {
  t.mock.method(console, 'warn', () => {});
  const sources = mockEventSource(t);
  const clock = mockTimers(t);
  const stream = new AgentEventStream('', 'task-1');
  const received = [];
  stream.on('llm:chunk', (data) => received.push(data.text));
  stream.enableReplayMode(30);
  stream.connect();
  sources[0].send('llm-chunk', 1, { text: 'first' });
  sources[0].send('llm-chunk', 2, { text: 'queued' });
  sources[0].fail();
  stream.connect();
  assert.deepEqual(clock.delays(), [30]);
  sources[1].send('llm-chunk', 1, { text: 'duplicate' });
  sources[1].send('llm-chunk', 3, { text: 'new' });
  clock.tick(30);
  clock.tick(30);
  assert.deepEqual(received, ['first', 'queued', 'new']);
  stream.disconnect();
  assert.deepEqual(clock.delays(), []);
});

test('旧流延迟到达的数据和 error 不影响替换后的流', (t) => {
  t.mock.method(console, 'warn', () => {});
  const sources = mockEventSource(t);
  const clock = mockTimers(t);
  const stream = new AgentEventStream('', 'task-1');
  const chunks = [];
  stream.on('llm:chunk', (data) => chunks.push(data.text));
  stream.connect();
  stream.connect();
  sources[0].send('llm-chunk', 1, { text: 'obsolete' });
  sources[1].send('llm-chunk', 1, { text: 'current' });
  assert.deepEqual(chunks, ['current']);
  sources[1].close();
  sources[0].fail();
  assert.deepEqual(clock.delays(), []);
  sources[1].fail();
  assert.deepEqual(clock.delays(), [2000]);
  stream.disconnect();
});

test('原生重连中没有额外计时器，有效事件重置退避，连续十次关闭只报告一次失败', (t) => {
  t.mock.method(console, 'warn', () => {});
  t.mock.method(console, 'error', () => {});
  const sources = mockEventSource(t);
  const clock = mockTimers(t);
  const stream = new AgentEventStream('', 'task-1');
  const failures = [];
  stream.on('task:failed', (data) => failures.push(data));
  stream.connect();
  sources[0].readyState = 0;
  sources[0].dispatchEvent(new Event('error'));
  assert.deepEqual(clock.delays(), []);
  sources[0].fail();
  clock.tick(2000);
  sources[1].send('task-started', 1, { taskId: 'task-1' });
  for (const delay of [2000, 4000, 8000, 16000, 30000, 30000, 30000, 30000, 30000]) {
    const source = sources.at(-1);
    source.fail();
    source.fail();
    assert.deepEqual(clock.delays(), [delay]);
    clock.tick(delay);
  }
  sources.at(-1).fail();
  sources.at(-1).fail();
  assert.deepEqual(clock.delays(), []);
  assert.deepEqual(failures, [{ taskId: 'task-1', error: 'Connection lost' }]);
  stream.disconnect();
});
