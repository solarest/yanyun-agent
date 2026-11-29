import assert from 'node:assert/strict';
import { spawnSync } from 'node:child_process';
import { mkdtemp, mkdir, rm, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { dirname, join } from 'node:path';
import { test } from 'node:test';
import { fileURLToPath } from 'node:url';
import { buildGraph, checkGraph } from '../scripts/import-graph.mjs';

const project = fileURLToPath(new URL('../tsconfig.json', import.meta.url));

async function fixture(t, files) {
  const root = await mkdtemp(join(tmpdir(), 'frontend-graph-'));
  t.after(() => rm(root, { recursive: true, force: true }));
  const config = {
    include: ['src'], compilerOptions: {
      module: 'ESNext', moduleResolution: 'bundler', baseUrl: '.', skipLibCheck: true,
      paths: { '@model/*': ['src/domain/*'], '@view/*': ['src/presentation/*'] },
    },
  };
  for (const [name, contents] of Object.entries({ ...files, 'tsconfig.json': JSON.stringify(config) })) {
    const target = join(root, name);
    await mkdir(dirname(target), { recursive: true });
    await writeFile(target, contents);
  }
  return join(root, 'tsconfig.json');
}

function edge(graph, from, to, kind) {
  return graph.edges.some(e => e.from === from && e.to === to && e.kind === kind);
}

test('真实源码依赖图包括配置源文件、入口样式、三斜线类型引用以及路径别名', () => {
  const graph = buildGraph(project);
  assert.deepEqual(checkGraph(graph), []);
  assert.ok(graph.files.includes('src/vite-env.d.ts'));
  assert.ok(edge(graph, 'src/main.tsx', 'src/presentation/App.tsx', 'runtime'));
  assert.ok(edge(graph, 'src/main.tsx', 'src/index.css', 'runtime'));
  assert.ok(edge(graph, 'src/vite-env.d.ts', 'vite/client', 'type'));
  assert.ok(edge(graph, 'src/domain/entities/events.ts', 'src/domain/entities/session.ts', 'type'));
  assert.deepEqual(graph.files, [...graph.files].sort());
});

test('类型引用循环可以消除，混合导入与动态 import 保留运行时边', async (t) => {
  const graph = buildGraph(await fixture(t, {
    'src/domain/a.ts': "import { B } from '@model/b'; export type A = { b?: B };",
    'src/domain/b.ts': "import type { A } from '@model/a'; export type B = { a?: A }; export const b = 1;",
    'src/presentation/page.ts': "import { type B, b } from '@model/b'; export const page = (x: B) => [x, b, import('@model/a')];",
    'src/presentation/types.ts': "export type A = import('@model/a').A; export type { B } from '@model/b';",
    'src/presentation/ambient.d.ts': '/// <reference path="../domain/b.ts" />',
  }));
  assert.deepEqual(checkGraph(graph), []);
  assert.ok(edge(graph, 'src/domain/a.ts', 'src/domain/b.ts', 'type'));
  assert.ok(edge(graph, 'src/domain/b.ts', 'src/domain/a.ts', 'type'));
  assert.ok(edge(graph, 'src/presentation/page.ts', 'src/domain/b.ts', 'runtime'));
  assert.ok(edge(graph, 'src/presentation/page.ts', 'src/domain/a.ts', 'runtime'));
  assert.ok(edge(graph, 'src/presentation/types.ts', 'src/domain/a.ts', 'type'));
  assert.ok(edge(graph, 'src/presentation/ambient.d.ts', 'src/domain/b.ts', 'type'));
});

test('运行时环、领域层通过类型依赖 UI、未解析的本地导入都报告具体路径', async (t) => {
  const invalidProject = await fixture(t, {
    'src/presentation/a.ts': "import './b'; export interface View { active: boolean }",
    'src/presentation/b.ts': "export const page = () => import('./a');",
    'src/domain/model.ts': "export type { View } from '@view/a'; import '@model/missing';",
  });
  const issues = checkGraph(buildGraph(invalidProject));
  assert.ok(issues.some(s => s.includes('src/presentation/a.ts -> src/presentation/b.ts -> src/presentation/a.ts')));
  assert.ok(issues.some(s => s.includes('src/domain/model.ts -> src/presentation/a.ts (type)')));
  assert.ok(issues.some(s => s.includes('src/domain/model.ts -> @model/missing')));
  const script = fileURLToPath(new URL('../scripts/import-graph.mjs', import.meta.url));
  const result = spawnSync(process.execPath, [script, '--check', invalidProject], { encoding: 'utf8' });
  assert.equal(result.status, 1);
  assert.equal(result.stderr.trim(), issues.join('\n'));
});
