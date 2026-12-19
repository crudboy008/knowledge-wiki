// 在离线打包时校验、渲染可信模板。只接受已脱敏的结构化交付，绝不复制外部脚本。
import { createHash } from 'node:crypto'
import { readFileSync, readdirSync, writeFileSync } from 'node:fs'
import { fileURLToPath, pathToFileURL } from 'node:url'
import { dirname, join } from 'node:path'
import Ajv from 'ajv/dist/2020.js'
import formats from 'ajv-formats'
import { createChecks } from './validation.js'

export const home = dirname(fileURLToPath(import.meta.url))
const root = join(home, '../..')
const read = file => readFileSync(file, 'utf8').replace(/^\uFEFF/, '').replaceAll('\r\n', '\n')
const json = file => JSON.parse(read(file))
const schema = json(join(root, 'contracts/评测报告.schema.json'))
const ajv = new Ajv()
formats(ajv)
const validate = ajv.compile(schema)
const hash = text => createHash('sha256').update(text).digest('base64')
const embedded = data => JSON.stringify(data).replace(/[<>&\u2028\u2029]/g, s => '\\u' + s.charCodeAt(0).toString(16).padStart(4,'0'))

// 所有入口共用，拒绝整批并保留原文供交付方排查，不把命中的内容打印进日志。
const privateText = /(?:\b(?:bearer|basic)\s+\S+|(?:^|[^a-z0-9])sk-[a-z0-9_-]{8,}|(?:^|[^a-z0-9])(?:(?:proxy-)?authorization|(?:set-)?cookie|(?:x-)?api[-_]?key|password|secret|(?:access_|refresh_)?token|client_secret|reasoning_content|private_reasoning|chain_of_thought|私有推理|私有思维链)["']?\s*[:=]|[a-z][a-z0-9+.-]*:\/\/[^\s/?#@]+@|-----BEGIN [A-Z ]*PRIVATE KEY-----|<think(?:ing)?>)/i
const machinePath = /(?:file:\/\/|(?:^|[^a-z0-9])[a-z]:[\\/]|\\\\[^\\\s]+\\|(?:^|[\s"'(（：=])(?:~\/|\/(?:users|home|opt|etc|mnt|tmp|root|var|private|srv|data)\/))/i

const localEndpoint = /(?:^|[^a-z0-9.-])(?:localhost|(?:127|10|0)\.\d{1,3}\.\d{1,3}\.\d{1,3}|(?:192\.168|169\.254|172\.(?:1[6-9]|2\d|3[01]))\.\d{1,3}\.\d{1,3}|\[::1\]|(?:[\w-]+\.)+(?:local|internal|lan|localhost))(?=$|[^\w.-])/i
const authUrl = /[a-z][a-z0-9+.-]{1,20}:\/\/[^\s<>"']*(?:@|[?#&](?!(?:keyword|productcode)=)[^&#=\s]*(?:token|auth|key|secret|password|signature|credential|code)[^&#=\s]*=)/i
function checkText(text) {
  for (let depth=0; depth<16; depth++) {
    if (privateText.test(text) || machinePath.test(text) || localEndpoint.test(text) || authUrl.test(text))
      throw Error('报告含认证信息、私有推理标记或本机路径，已阻止导出')
    const next = text.replace(/\\(?:u[\da-f]{4}|["\\/bfnrt])/gi, v => JSON.parse('"' + v + '"'))
      .replace(/(?:%[\da-f]{2})+/gi, v => { try { return decodeURIComponent(v) } catch { return v } })
    if (next===text) return
    text=next
  }
  throw Error('报告文本转义层数超限')
}
function checkPublic(value) {
  if (typeof value==='string') checkText(value)
  else if (value && typeof value==='object') {
    for (const [key,child] of Object.entries(value)) {
      checkText(key)
      checkPublic(child)
    }
  }
}

export function renderReport(data) {
  if (!validate(data)) throw Error('报告字段不符合契约 ' + ajv.errorsText(validate.errors))
  if (/^demo-/i.test(data.元数据.批次编号) && data.元数据.数据性质 !== '模拟') throw Error('演示批次仅可标注为模拟')
  checkPublic(data)
  createChecks(schema).验证(data)
  const mark = readFileSync(join(home,'../public/assets/wiki.png')).toString('base64')
  const styles = read(join(home,'report.css')).replaceAll('__WIKI_LOGO__','data:image/png;base64,' + mark)
  const script = "'use strict';\n" + read(join(home,'validation.js')).replace('export function createChecks','function createChecks') +
    '\n' + read(join(home,'report.js'))
  const slots = { STYLES:styles, SCRIPT:script, SCRIPT_HASH:hash(script), STYLE_HASH:hash(styles), SCHEMA:embedded(schema), DATA:embedded(data) }
  // 一次性替换，避免数据里的占位符或替换字符被二次解析。
  return read(join(home,'report.html')).replace(/__([A-Z_]+)__/g, (_, key) => {
    if (!Object.hasOwn(slots,key)) throw Error('未知的报告模板位置')
    return slots[key]
  })
}

function lines(file) { return read(file).trimEnd().split('\n').map(s => JSON.parse(s)) }
function pack(history, version='v1') {
  const dir = join(root,'benchmarks',history ? '银行制度14份81题' : '银行制度50份305题')
  const docs = {}
  const source = join(dir, json(join(dir, '评测包.json')).正文目录)
  for (const file of readdirSync(source).filter(name => name.endsWith('.md')).sort()) {
    const id = file.split('_')[0]
    if (!/^[A-Z]\d+$/.test(id) || docs[id]) throw Error('制度编号有误或重复 ' + file)
    docs[id] = { name:file.slice(id.length + 1, -3), lines:read(join(source,file)).split('\n') }
  }
  const gold = history ? [] : lines(join(dir,'黄金数据集',version,'标准知识点.jsonl'))
  const standards = new Map(gold.map(x => [x.案例编号, x]))
  const rows = lines(join(dir, history ? '评分依据-本地修订版.jsonl' : '逐题评分包.jsonl'))
  const questions = rows.map(item => {
    const r = history ? item : item.题库记录
    const standard = standards.get(r.案例编号)
    if (!history && (!standard || standard.测试问题 !== r.测试问题)) throw Error('标准与题目不匹配 ' + r.案例编号)
    const points = standard ? { 行为要求:standard.行为要求, 必要知识点:standard.必要知识点, 行为检查:standard.行为检查,
      条件示例:standard.条件示例, 判定边界:standard.判定边界 } : null
    if (points) for (const point of [...points.必要知识点,...points.行为检查,...points.条件示例]) {
      for (const ref of point.依据) {
        const [id,n] = ref.split(':')
        if (!docs[id]?.lines[Number(n)-1]) throw Error('依据未定位 ' + ref)
      }
    }
    return { id:r.案例编号, kind:r.问题类型, question:r.测试问题, answer:standard?.修订参考答案 ?? r.预期答案,
      original:r['原版预期答案（含行为）'], note:[r.修订注释 ?? r['修订注释（2026-12-16）'],r.既有修订依据 ?? r['正文依据（文件编号及行号）']].filter(Boolean).join('　'),
      expected:r.应命中文档, points, review:item['文档复核意见（未自动裁定）'] ?? null,
      origins:(item.正文核对 ?? []).map(x => x.文档.split('_')[0] + ':' + x.行号) }
  })
  if (new Set(questions.map(q => q.id)).size !== questions.length || !history && standards.size !== rows.length)
    throw Error('评测集题号重复或标准数量不符')
  return { docs, questions }
}

// 只有仓库中明确供演示的交付和审阅后的批次才进入静态目录。不会扫描运行或评测目录。
export function catalog(emit) {
  const editions = ['v2','v1'].map(version => {
    const frozen=join(root,'benchmarks/银行制度50份305题/黄金数据集',version,'冻结清单.json')
    const digest=createHash('sha256').update(readFileSync(frozen)).digest('hex')
    const data=pack(false,version)
    return {version,data,digest,fingerprint:json(frozen).评测包指纹,questions:new Map(data.questions.map(q=>[q.id,q.question]))}
  })
  const batches = []
  const names = new Set()
  const files = readdirSync(join(home,'batches')).filter(x => x.endsWith('.json')).sort()
  const reports = files.map(file => json(join(home,'batches',file)))
  const example=json(join(root,'contracts/examples/评测报告样例.json'))
  if (example.元数据.数据性质!=='模拟' || !/^demo-/i.test(example.元数据.批次编号)) throw Error('自带样例须使用模拟标识和演示批次号')
  reports.push(example)
  const first=join(root,'benchmarks/银行制度14份81题')
  for (const file of ['评分标准-第1版/00-裁判手册.md','盲测问题.jsonl']) emit('history/'+file.split('/').pop(),read(join(first,file)))
  for (const report of reports) {
    const m = report.元数据
    const html = renderReport(report)
    const id = m.批次编号
    if (names.has(id.toLowerCase())) throw Error('交付批次编号重复 ' + id)
    names.add(id.toLowerCase())
    const path = 'reports/' + id + '.html'
    emit(path,html)
    const matched = m.数据性质==='模拟' ? undefined :
      editions.find(e=>m.黄金清单摘要===e.digest && m.评测包指纹===e.fingerprint)
    const ids=matched ? report.逐题.filter(q=>matched.questions.get(q.案例编号)===q.测试问题).map(q=>q.案例编号) : []
    batches.push({ id, ids, version:matched?.version, path, title:m.报告名称, pack:m.评测集, time:m.生成时间, count:m.计划题数, simulation:m.数据性质==='模拟' })
  }
  const sets = []
  for (const {version,data} of [...editions,{version:'first',data:pack(true)}]) {
    const history=version==='first'
    const path=history?'first.json':version==='v2'?'current.json':'v1.json'
    emit(path,JSON.stringify(data))
    sets.push({ path,version,history,docs:Object.keys(data.docs).length,questions:data.questions.length,
      points:data.questions.reduce((n,q)=>n+(q.points?.必要知识点.length??0),0) })
  }
  emit('catalog.json',JSON.stringify({ batches, sets }))
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  const [, , source, target] = process.argv
  if (!source || !target || !target.endsWith('.html')) throw Error('请提供已脱敏的报告数据和新的 .html 文件名')
  writeFileSync(target, renderReport(json(source)), { flag:'wx' })
}
