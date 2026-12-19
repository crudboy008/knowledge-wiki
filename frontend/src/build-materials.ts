import type { Doc } from './api/contracts'
import { button, node } from './dom'
import { Pager } from './pager'

export class BuildMaterials {
  private readonly summary = node('summary')
  private readonly list = node('div')
  readonly element = node('details', 'panel build-materials', this.summary, this.list)
  /** 本次构建的输入清单，由服务端完整返回。 */
  private documents: readonly Doc[] | undefined

  constructor(
    private readonly pager: Pager,
    private readonly showTrace: (doc: Doc) => void,
  ) {}

  update(documents: Doc[]) {
    if (this.documents?.length === documents.length && documents.every((doc, index) => {
      const previous = this.documents?.[index]
      return previous?.doc_id === doc.doc_id && previous.name === doc.name
        && previous.date === doc.date && previous.synthetic === doc.synthetic
    })) return
    this.documents = documents
    this.summary.textContent = `输入资料 · ${documents.length} 份`
    this.render()
  }

  private render() {
    const documents = this.documents ?? []
    if (!documents.length) {
      this.list.replaceChildren(node('p', 'muted', '暂无输入资料记录。'))
      return
    }
    const rows = node('ul', 'build-material-list')
    for (const doc of this.pager.slice(documents)) {
      const trace = button('查看加工轨迹', () => this.showTrace(doc), 'link')
      trace.setAttribute('aria-label', `查看 ${doc.name} 的加工轨迹`)
      rows.append(node('li', '', node('div', 'build-material-name', node('span', '', doc.name),
        doc.synthetic && node('span', 'tag', '模拟材料'), doc.date && node('small', '', doc.date)), trace))
    }
    this.list.replaceChildren(rows, this.pager.controls(documents.length, () => this.render()))
  }
}
