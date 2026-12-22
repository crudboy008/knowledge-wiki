// 仅收本版原件编号及其实际贡献页号。名称、正文、路径不进入判定。
import { readFileSync } from 'node:fs'
import {
  findSharedConcepts, findAffectedSources, findReconciliationSlugs, findLateAffectedSources,
} from '../vendor/llm_wiki_compiler/deps.mjs'

const { sources, removed, extracted, fresh } = JSON.parse(readFileSync(0, 'utf8'))
const state = { sources: Object.fromEntries(Object.entries(sources).map(([id, concepts]) => [id, { concepts }])) }
const deleted = [{ file: removed, status: 'deleted' }]
const shared = [...findSharedConcepts(removed, state)]
const affected = findAffectedSources(state, deleted)
const changes = [...deleted, ...affected.map(file => ({ file, status: 'changed' }))]
const rebuild = [...findReconciliationSlugs(state, changes)]
const result = Object.entries(fresh).map(([sourceFile, keys]) => ({
  sourceFile, concepts: keys.map(concept => ({ concept })),
}))
const late = findLateAffectedSources(result, state, changes, new Set(extracted), deleted)
process.stdout.write(JSON.stringify({ shared, affected, rebuild, late }))
