import type { Doc } from './api/contracts'

/** 在当前版本的清单内判断同名，编号只用于区分展示。 */
export function duplicateSourceNames(documents: readonly Doc[]) {
  const seen = new Set<string>()
  const duplicates = new Set<string>()
  for (const doc of documents) {
    if (seen.has(doc.name)) duplicates.add(doc.name)
    seen.add(doc.name)
  }
  return duplicates
}

export function sourceLabel(doc: Doc, duplicates: ReadonlySet<string>) {
  return duplicates.has(doc.name) ? `${doc.name}（${doc.doc_id}）` : doc.name
}
