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

test('回放按接收顺序派发，重复序号不占队列，未处理事件仍占据一个播放间隔', (t) => {
  const connections = mockEventSource(t);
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
  const tick = () => {
    const timer = waiting.shift();
    assert.equal(timer.delay, 30);
    timer.run();
  };
  tick();
  assert.deepEqual(received, ['first']);
  tick();
  assert.deepEqual(received, ['first', 'last']);
  tick();
  assert.equal(waiting.length, 0);
  stream.disconnect();
});
