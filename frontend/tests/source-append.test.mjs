import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import ts from 'typescript';

const src = readFileSync(new URL('../src/source-append.ts', import.meta.url), 'utf8');
const { outputText } = ts.transpileModule(src, { compilerOptions: { module: ts.ModuleKind.ESNext, target: ts.ScriptTarget.ES2022 } });
const code = 'const api={runDocuments:async()=>({documents:[]})};\n' + outputText.split('\n').filter((l) => !l.includes('api/client')).join('\n');
const { planAppend } = await import(`data:text/javascript;base64,${Buffer.from(code, 'utf8').toString('base64')}`);

const mk = (name, rel = '') => {
  const f = new File(['x'], name);
  if (rel) Object.defineProperty(f, 'webkitRelativePath', { value: rel, configurable: true });
  return f;
};

test('目录过滤且原File不变', () => {
  const md = mk('a.md', 'dir/a.md'), txt = mk('b.txt', 'dir/b.txt');
  const p = planAppend([{ doc_id: 'd0', name: 'old.md' }], [md, txt]);
  assert.deepEqual(
    { acc: p.accepted.map((x) => [x.seq, x.name, x.relPath, x.file === md && md.name === 'a.md']), skip: p.skipped.map((x) => [x.name, x.relPath, Boolean(x.reason)]), counts: p.counts },
    { acc: [[1, 'a.md', 'dir/a.md', true]], skip: [['b.txt', 'dir/b.txt', true]], counts: { inherited: 1, added: 1, total: 2, skipped: 1 } },
  );
});

test('同名多份含旧件与本轮内部重名', () => {
  const a1 = mk('dup.md', 'x/dup.md'), a2 = mk('dup.md', 'y/dup.md'), b1 = mk('in.md', 'x/in.md'), b2 = mk('in.md', 'y/in.md');
  const p = planAppend([{ doc_id: 'd1', name: 'dup.md' }], [a1, a2, b1, b2]);
  assert.deepEqual(
    { conflicts: p.conflicts, sameRefs: p.accepted.map((x) => x.file) },
    {
      conflicts: [
        { name: 'dup.md', oldCount: 1, newCount: 2, oldIds: ['d1'], newItems: [{ seq: 1, relPath: 'x/dup.md' }, { seq: 2, relPath: 'y/dup.md' }] },
        { name: 'in.md', oldCount: 0, newCount: 2, oldIds: [], newItems: [{ seq: 3, relPath: 'x/in.md' }, { seq: 4, relPath: 'y/in.md' }] },
      ],
      sameRefs: [a1, a2, b1, b2],
    },
  );
});
