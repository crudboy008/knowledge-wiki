import assert from 'node:assert/strict'
import { test } from 'node:test'
import { readFileSync } from 'node:fs'
import { createHash } from 'node:crypto'
import { catalog, renderReport } from '../reports/package.mjs'

const sample = () => JSON.parse(readFileSync(new URL('../../contracts/examples/评测报告样例.json',import.meta.url),'utf8'))

test('静态目录包含两版黄金集和首轮评测集，样例不关联正式题号', () => {
  const assets = new Map()
  catalog((name,body)=>assets.set(name,body))
  const { batches, sets } = JSON.parse(assets.get('catalog.json'))
  assert.deepEqual(sets.map(x => [x.questions,x.docs]),[[305,50],[305,50],[81,14]])
  const q = JSON.parse(assets.get('current.json')).questions
  assert.equal(q.reduce((n,x)=>n+x.points.必要知识点.length,0),1210)
  assert.equal(JSON.parse(assets.get('v1.json')).questions.reduce((n,x)=>n+x.points.必要知识点.length,0),1303)
  const demo = batches.find(x=>x.id===sample().元数据.批次编号)
  assert.ok(demo.simulation && assets.has(demo.path))
  assert.deepEqual(demo.ids,[])
})

test('单文件锁定内联脚本与样式，原文不会提前结束数据块', () => {
  const data=sample()
  const payload='https://example.org/rules?keyword=test&productCode=123 </script><script>alert("x")</script> __SCRIPT__ $&'
  data.元数据.报告名称=payload
  const page=renderReport(data)
  assert.ok(!page.includes(payload))
  assert.equal(JSON.parse(page.match(/<script id="report-data" type="application\/json">([\s\S]*?)<\/script>/)[1]).元数据.报告名称,payload)
  for (const [,s] of page.matchAll(/<(?:script|style)>([\s\S]*?)<\/(?:script|style)>/g)) {
    assert.ok(page.includes('sha256-'+createHash('sha256').update(s).digest('base64')))
  }
})

test('打包前拒绝无效结构、伪装为实测的样例、凭据、私有内容和路径', () => {
  const data=sample()
  assert.throws(()=>renderReport({}),/契约/)
  data.元数据.数据性质='实测'
  assert.throws(()=>renderReport(data),/模拟/)
  for (const x of ['https://example.org/?%2573ignature=fake','https://example.org/?signature=fake','https://example.org/#key=fake','127.0.0.1:18000/v1','http://localhost:8123','C:/tmp/example','D:\\data\\test','/home/user/test','Bearer fixture','token=fake',
    'https://unit.invalid/?%61pi_key=fake','{"private_reasoning":"synthetic"}',String.raw`\u0042earer fake`]) {
    data.元数据.数据性质='模拟'
    data.元数据.报告名称=x
    assert.throws(()=>renderReport(data),/已阻止/)
  }
})
