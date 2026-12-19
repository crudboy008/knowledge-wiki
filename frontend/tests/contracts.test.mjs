import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { test } from 'node:test'
import Ajv2020 from 'ajv/dist/2020.js'
import addFormats from 'ajv-formats'
import { parse } from 'yaml'

const contract = parse(readFileSync(new URL('../../contracts/接口定义.yaml', import.meta.url), 'utf8'))
const samples = JSON.parse(readFileSync(new URL('../../contracts/examples/接口契约样例.json', import.meta.url), 'utf8'))

// 严格类型提示无法从条件分支推断外层类型。仍按接口定义执行类型、格式和组合约束校验。
const ajv = new Ajv2020({ allErrors: true, strictTypes: false })
addFormats(ajv)

// binary（上传文件）是多段表单传输标记。样例只包含解析后的字段，不校验文件字节。
ajv.addFormat('binary', true)

// 保留 OpenAPI（接口定义）的组件路径，使各结构中的引用直接指向同一份定义。
const schemaDocumentId = 'urn:knowledge-wiki:api-schemas'
ajv.addKeyword({ keyword: 'components', schemaType: 'object' })
ajv.addSchema({ $id: schemaDocumentId, components: { schemas: contract.components.schemas } })

function validatorFor(schemaName) {
  const validate = ajv.getSchema(`${schemaDocumentId}#/components/schemas/${schemaName}`)
  assert.ok(validate, `接口定义缺少结构 ${schemaName}`)
  return validate
}

function payload(sampleName) {
  assert.ok(Object.hasOwn(samples, sampleName), `缺少共享样例 ${sampleName}`)
  return samples[sampleName].payload
}

// 所有共享报文都进入实际校验，新增的样例无需再注册。
for (const [name, sample] of Object.entries(samples)) {
  test(`共享报文符合接口定义 · ${name}`, () => {
    const validate = validatorFor(sample.schema)
    assert.ok(validate(sample.payload), ajv.errorsText(validate.errors, { separator: '\n' }))
  })
}

test('构建样例覆盖选材、受理、发布事件和取消终态', () => {
  const fromSample = payload('build_from_sample')
  const fromVersion = payload('build_from_version')
  const queued = payload('build_accepted')
  const published = payload('build_published_event')
  const cancelled = payload('build_cancelled')

  // confirmed（外发确认）对两种选材方式均为真，保留编号属于旧版选材。
  assert.equal(fromSample.confirmed, true)
  assert.ok(fromSample.sample_id)
  assert.equal(fromVersion.confirmed, true)
  assert.ok(fromVersion.base_run_id)
  assert.ok(fromVersion.keep_ids.length > 0)

  // 状态样例彼此独立。发布与取消分别示范备选结果。
  assert.equal(queued.status, 'queued')
  assert.equal(queued.finished_at, null)
  assert.equal(published.status, 'ready')
  assert.equal(published.phase, null)
  assert.ok(published.doc_ids.length > 0)
  assert.equal(cancelled.status, 'cancelled')
  assert.equal(cancelled.cancel_requested, true)
  assert.ok(cancelled.finished_at)
})

test('知识回答增量按流和序号归属，两路成功事件各自携带完整快照', () => {
  const running = payload('turn_running')
  const done = payload('answer_done')
  const comparison = payload('comparison_done_event')
  const comparisonTurn = payload('comparison_done')
  const fragments = [payload('answer_first_delta'), payload('answer_next_delta')]

  for (const [index, event] of fragments.entries()) {
    assert.equal(event.kind, 'delta')
    assert.equal(event.seq, index + 1)
    assert.equal(event.chat_id, running.chat_id)
    assert.equal(event.turn_no, running.turn_no)
    assert.equal(event.stream_id, running.wiki.stream_id)
    assert.equal(event.mode, 'wiki')
    assert.equal(event.result, null)
  }

  assert.equal(done.chat_id, running.chat_id)
  assert.equal(done.turn_no, running.turn_no)
  assert.equal(done.stream_id, running.wiki.stream_id)
  assert.equal(done.seq, fragments.length + 1)
  assert.equal(done.kind, 'done')
  assert.equal(done.mode, 'wiki')
  assert.equal(done.delta, null)
  assert.deepEqual(done.result, payload('turn_supported').wiki)
  assert.deepEqual(done.result, comparisonTurn.wiki)

  // 原文对照可以直接收到终态快照。流编号独立，同轮的知识回答仍然保留。
  assert.equal(comparison.chat_id, comparisonTurn.chat_id)
  assert.equal(comparison.turn_no, comparisonTurn.turn_no)
  assert.equal(comparison.kind, 'done')
  assert.equal(comparison.mode, 'raw')
  assert.equal(comparison.delta, null)
  assert.notEqual(comparison.stream_id, done.stream_id)
  assert.deepEqual(comparison.result, comparisonTurn.raw)
})

for (const [eventName, turnName, kind] of [
  ['answer_stopped', 'turn_stopped', 'stopped'],
  ['answer_failed', 'turn_failed', 'failed'],
]) {
  test(`回答终态保留执行状态并清除临时正文 · ${kind}`, () => {
    const event = payload(eventName)
    const turn = payload(turnName)

    assert.equal(event.kind, kind)
    assert.equal(event.chat_id, turn.chat_id)
    assert.equal(event.turn_no, turn.turn_no)
    assert.equal(event.delta, null)
    assert.deepEqual(event.result, turn.wiki)
    assert.equal(event.result.status, kind)
    assert.equal(event.result.answer, null)
    assert.equal(event.result.evidence, null)
    assert.deepEqual(event.result.citations, [])
    assert.equal(turn.gap, null)
    if (kind === 'failed') {
      assert.equal(event.result.error.code, 'MODEL_UNAVAILABLE')
    } else {
      assert.equal(event.result.error, null)
    }
  })
}

test('缺证、部分有据和冲突分别保留相应引用与缺口', () => {
  const missing = payload('turn_missing')
  const partial = payload('turn_partial')
  const conflict = payload('turn_conflict')

  assert.equal(missing.wiki.status, 'done')
  assert.equal(missing.wiki.evidence, 'missing')
  assert.deepEqual(missing.wiki.citations, [])
  assert.ok(missing.gap)
  assert.equal(partial.wiki.evidence, 'partial')
  assert.ok(partial.wiki.citations.length > 0)
  assert.ok(partial.gap)
  assert.equal(conflict.wiki.evidence, 'conflict')
  assert.ok(new Set(conflict.wiki.citations.map(({ cid }) => cid)).size >= 2)
  assert.equal(conflict.gap, null)
})

test('接口定义允许用单条同时记载双方说法的引文交付冲突', () => {
  const conflict = structuredClone(payload('turn_conflict'))
  conflict.wiki.answer = '同一公告记录甲方主张每股八美元、乙方主张每股九美元。[1]'
  conflict.wiki.citations.splice(1)
  conflict.wiki.citations[0].zh.excerpt = '甲方主张每股八美元、乙方主张每股九美元。'

  const validate = validatorFor('Turn')
  assert.ok(validate(conflict), ajv.errorsText(validate.errors))
})

test('回答终态的完整快照与事件属于同一执行流', () => {
  // JSON Schema（数据结构）可约束两处字段的类型，流编号相同另作断言。
  for (const { schema, payload: event } of Object.values(samples)) {
    if (schema === 'AnswerEvent' && event.result !== null) {
      assert.equal(event.result.stream_id, event.stream_id)
    }
  }
})

const invalidCases = [
  ['提问正文只有空白', 'ask_question', (data) => { data.question = ' \t\n' }],
  ['提问夹带已移除的外发确认', 'ask_question', (data) => { data.confirmed = true }],
  ['构建未经确认', 'build_from_sample', (data) => { data.confirmed = false }],
  ['混用内置样例和旧版资料', 'build_from_version', (data) => { data.sample_id = 'demo' }],
  ['空保留清单又未上传资料', 'build_from_version', (data) => { data.keep_ids = [] }],
  ['取消终态未保留取消标记', 'build_cancelled', (data) => { data.cancel_requested = false }],
  ['已终止的构建缺少结束时间', 'build_cancelled', (data) => { data.finished_at = null }],
  ['构建事件使用无时区时间', 'build_published_event', (data) => { data.at = '2026-12-14T09:01:00' }],
  ['增量没有正文片段', 'answer_first_delta', (data) => { data.delta = '' }],
  ['临时正文不能携带终态', 'answer_preview', (data) => { data.result = payload('answer_done').result }],
  ['临时正文片段不能是空串', 'answer_preview', (data) => { data.delta = '' }],
  ['对照事件夹带知识回答结果', 'comparison_done_event', (data) => { data.result.mode = 'wiki' }],
  ['停止终态保留了临时正文', 'answer_stopped', (data) => { data.result.answer = '临时正文' }],
  ['失败终态缺少错误详情', 'answer_failed', (data) => { data.result.error = null }],
  ['完成事件携带执行中快照', 'answer_done', (data) => { data.result = payload('turn_running').wiki }],
  ['部分有据却没有缺口', 'turn_partial', (data) => { data.gap = null }],
  ['缺证的回答附有引用', 'turn_missing', (data) => {
    data.wiki.citations = payload('turn_supported').wiki.citations
  }],
  ['冲突的回答没有引用', 'turn_conflict', (data) => { data.wiki.citations = [] }],
  ['冲突的回答重复附上完全相同的引用对象', 'turn_conflict', (data) => {
    data.wiki.citations[1] = structuredClone(data.wiki.citations[0])
  }],
]

for (const [label, sampleName, change] of invalidCases) {
  test(`接口定义拒绝反例 · ${label}`, () => {
    const { schema } = samples[sampleName]
    const invalid = structuredClone(payload(sampleName))
    change(invalid)
    assert.equal(validatorFor(schema)(invalid), false)
  })
}

test('查读中只接收可见记录，完成信号不附正文或查读对象', () => {
  const validate=validatorFor('AnswerEvent')
  const event={...payload('answer_preview'),delta:null,kind:'retrieval'}
  const retrieval={title:'检索资料',detail:'查读公开公告'}
  assert.ok(validate({...event,retrieval}),ajv.errorsText(validate.errors))
  assert.ok(validate({...event,kind:'retrieval_done'}))
  assert.equal(validate(event),false)
  assert.equal(validate({...event,retrieval,kind:'retrieval_done'}),false)
  assert.equal(validate({...event,retrieval,delta:'错误附带正文'}),false)
  assert.equal(validate({...event,retrieval:{...retrieval,secret:'不应存在'}}),false)
})
