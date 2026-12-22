import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { test } from 'node:test'
import ts from 'typescript'

const loadTs = (rel, deps = {}) => {
  let code = ts.transpileModule(readFileSync(new URL(rel, import.meta.url), 'utf8'), {
    compilerOptions: { module: ts.ModuleKind.ESNext, target: ts.ScriptTarget.ES2022 },
  }).outputText
  for (const [k, v] of Object.entries(deps)) code = code.replaceAll(`'${k}'`, JSON.stringify(v))
  return `data:text/javascript;base64,${Buffer.from(code).toString('base64')}`
}

const clientUrl = loadTs('../src/api/client.ts')
const domUrl = loadTs('../src/dom.ts', { './api/client': clientUrl })
const dom = await import(domUrl)
const kr = await import(loadTs('../src/knowledge-reading.ts', { './dom': domUrl }))

const dir = [
  { page_id: 'questions-d0001', title: '合成制度·疑问' },
  { page_id: 'policy-a', title: '合规制度' },
  { page_id: 'ITEM-1', title: '甲规则' },
  { page_id: 'item-1', title: '乙规则' },
]
const index = dom.createKnowledgePageIndex(dir)

test('全角疑问、中文可见未登记不造跳转、目录歧义、缺失目标与代码保护', () => {
  assert.equal(kr.replaceKnowledgeLinksInText, dom.replaceKnowledgeLinksInText)
  assert.equal(dom.replaceKnowledgeLinksInText('见［［ ｑｕｅｓｔｉｏｎｓ － ｄ０００１ ］］。', index), '见合成制度·疑问。')
  assert.equal(dom.resolveClickableKnowledgeLink(' ｑｕｅｓｔｉｏｎｓ － ｄ０００１ ', [dir[0]], index)?.page_id, 'questions-d0001')
  assert.equal(dom.resolveKnowledgeLinkDisplay('[[policy-a]]', index), '合规制度')
  assert.equal(dom.resolveClickableKnowledgeLink('policy-a', [dir[0]], index), null)
  assert.equal(dom.resolveKnowledgeLinkDisplay('[[未登记制度]]', index), '未登记制度')
  assert.equal(dom.resolveClickableKnowledgeLink('未登记制度', dir, index), null)
  assert.equal(index.resolve('ITEM - 1').status, 'ambiguous')
  assert.equal(dom.resolveKnowledgeLinkDisplay('[[ＩＴＥＭ－１]]', index), '相关知识页')
  assert.equal(dom.resolveClickableKnowledgeLink('ITEM - 1', [dir[2]], index), null)
  assert.equal(index.resolve('missing-ref-99').status, 'missing')
  assert.equal(dom.resolveKnowledgeLinkDisplay('[[missing-ref-99]]', index), '相关知识页')
  assert.equal(dom.resolveKnowledgeLinkDisplay('[[missing-ref-99|补充口径]]', index), '补充口径')
  assert.equal(dom.resolveClickableKnowledgeLink('missing-ref-99', dir, index), null)
  const sample = '行内 `[[policy-a]]` 与 [[policy-a]]\n```\n[[questions-d0001]]\n```'
  assert.equal(dom.replaceKnowledgeLinksInText(sample, index), '行内 `[[policy-a]]` 与 合规制度\n```\n[[questions-d0001]]\n```')
  assert.equal(dom.formatStreamingKnowledgeText('代码 `[[policy-a', index), '代码 `[[policy-a')
})
