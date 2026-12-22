import type { Build, Doc, Library } from './api/contracts';
import { api } from './api/client';
import type { Dialog } from './dom';

export interface SourceAppendOptions {
  library: Library;
  base: string; versionLabel?: string;
  model: { destination: string; ready: boolean };
  uncertain: boolean;
  showHistory(): void;
  submit(input: Build & { operation: 'append'; allow_same_name: boolean }, stillOpen: () => boolean): Promise<void>;
}

export interface AppendPlan {
  accepted: { seq: number; name: string; relPath: string; file: File }[];
  skipped: { name: string; relPath: string; reason: string }[];
  conflicts: { name: string; oldCount: number; newCount: number; oldIds: string[]; newItems: { seq: number; relPath: string }[] }[];
  counts: { inherited: number; added: number; total: number; skipped: number };
}

export function planAppend(baseDocs: readonly Doc[], files: readonly File[]): AppendPlan {
  const accepted: AppendPlan['accepted'] = [], skipped: AppendPlan['skipped'] = [];
  for (const file of files) {
    const relPath = file.webkitRelativePath || '';
    if (!/\.md$/i.test(file.name)) skipped.push({ name: file.name, relPath, reason: '仅支持.md' });
    else accepted.push({ seq: accepted.length + 1, name: file.name, relPath, file });
  }
  const oldM = new Map<string, string[]>(), newM = new Map<string, { seq: number; relPath: string }[]>();
  for (const d of baseDocs) oldM.set(d.name, [...(oldM.get(d.name) ?? []), d.doc_id]);
  for (const a of accepted) newM.set(a.name, [...(newM.get(a.name) ?? []), { seq: a.seq, relPath: a.relPath }]);
  const conflicts: AppendPlan['conflicts'] = [];
  for (const [name, newItems] of newM) {
    const oldIds = oldM.get(name) ?? [];
    if (oldIds.length || newItems.length > 1) conflicts.push({ name, oldCount: oldIds.length, newCount: newItems.length, oldIds, newItems });
  }
  return { accepted, skipped, conflicts, counts: { inherited: baseDocs.length, added: accepted.length, total: baseDocs.length + accepted.length, skipped: skipped.length } };
}

function el<K extends keyof HTMLElementTagNameMap>(tag: K, cls = '', text?: string): HTMLElementTagNameMap[K] {
  const n = document.createElement(tag);
  if (cls) n.className = cls;
  if (text !== undefined) n.textContent = text;
  return n;
}

export function openSourceAppend(options: SourceAppendOptions, dialog: Dialog): void {
  const { library, base, model, versionLabel } = options; let uncertain = Boolean(options.uncertain);
  const root = el('div'), body = el('div');
  let active = true, loaded = false, busy = false, dupOk = false, outOk = false;
  let loadErr = '', subErr = '', baseDocs: Doc[] = [], picked: File[] = [];
  const stillOpen = (): boolean => active && dialog.element.open && root.isConnected && dialog.element.contains(root);
  const mkIn = (dir: boolean): HTMLInputElement => {
    const i = el('input');
    i.type = 'file'; i.multiple = true; i.hidden = true;
    if (dir) i.setAttribute('webkitdirectory', '');
    i.addEventListener('change', () => {
      if (busy || !stillOpen()) return;
      picked = i.files ? Array.from(i.files) : [];
      i.value = ''; dupOk = false; outOk = false; subErr = ''; render();
    });
    return i;
  };
  const fIn = mkIn(false), dIn = mkIn(true);
  root.append(fIn, dIn, body);
  const mkUl = (items: string[], cls = ''): HTMLUListElement => {
    const u = el('ul');
    for (const t of items) u.append(el('li', cls, t));
    return u;
  };
  const mkChk = (ck: boolean, txt: string, set: (v: boolean) => void): HTMLLabelElement => {
    const l = el('label', 'row'), c = el('input');
    c.type = 'checkbox'; c.checked = ck; c.disabled = busy;
    c.addEventListener('change', () => { set(c.checked); render(); });
    l.append(c, el('span', '', txt));
    return l;
  };
  const mkBtn = (txt: string, fn: () => void, cls = '', dis = false): HTMLButtonElement => {
    const b = el('button', cls, txt);
    b.type = 'button'; b.disabled = dis; b.addEventListener('click', fn);
    return b;
  };
  const render = (): void => {
    fIn.disabled = dIn.disabled = busy;
    const plan = planAppend(baseDocs, picked);
    const ns: Node[] = [el('p', 'muted', `库：${library.name}｜基版：${versionLabel?.trim() || base}`), el('p', 'muted', '提示：一轮一候选，完成后需手动启用。')];
    if (!loaded && !loadErr) ns.push(el('p', 'muted', '正在加载基版清单...'));
    else if (loadErr) ns.push(el('p', 'muted', `加载失败：${loadErr}`));
    else {
      const st = el('div', 'row');
      st.append(el('span', 'chip', `继承 ${plan.counts.inherited}`), el('span', 'chip', `新增 ${plan.counts.added}`), el('span', 'chip', `合计 ${plan.counts.total}`), el('span', 'chip', `略过 ${plan.counts.skipped}`));
      ns.push(st);
      if (baseDocs.length) ns.push(el('p', 'muted', '基版清单：'), mkUl(baseDocs.map((d) => `${d.name}（${d.doc_id}）`), 'muted'));
    }
    const pr = el('div', 'row');
    pr.append(mkBtn('选择文件', () => fIn.click(), '', busy), mkBtn('选择目录', () => dIn.click(), '', busy));
    ns.push(pr);
    if (plan.accepted.length) ns.push(el('p', '', '待追加：'), mkUl(plan.accepted.map((a) => `#${a.seq} ${a.name}${a.relPath ? `（${a.relPath}）` : ''}`)));
    else ns.push(el('p', 'muted', '请至少选择一个.md文档。'));
    if (plan.skipped.length) ns.push(el('p', 'muted', '已略过：'), mkUl(plan.skipped.map((s) => `${s.name}${s.relPath ? `（${s.relPath}）` : ''}：${s.reason}`), 'muted'));
    if (plan.conflicts.length) {
      ns.push(
        el('p', '', '同名冲突：'),
        mkUl(plan.conflicts.map((c) => `${c.name}（旧${c.oldCount}/新${c.newCount}；旧编号：${c.oldIds.join(',') || '无'}；新件：${c.newItems.map((i) => `#${i.seq}${i.relPath ? ' ' + i.relPath : ''}`).join('、')}）`)),
        mkChk(dupOk, '确认以上同名文档全部原名并存', (v) => { dupOk = v; }),
      );
    }
    ns.push(mkChk(outOk, `确认外发至 ${model.destination}（含新增、已有知识、按需查证旧件）`, (v) => { outOk = v; }));
    if (!model.ready) ns.push(el('p', 'muted', `模型 ${model.destination} 未就绪，禁提交。`));
    if (uncertain) ns.push(el('p', 'muted', '当前存在不确定的提交回执，已禁止再次提交，请先查看历史核对回执。'));
    if (subErr) ns.push(el('p', 'muted', `提交失败：${subErr}`));
    const blocked = !loaded || loadErr !== '' || busy || !model.ready || uncertain || !plan.accepted.length || (plan.conflicts.length > 0 && !dupOk) || !outOk;
    const act = el('div', 'row');
    act.append(
      mkBtn('查看历史', () => { dialog.close(); options.showHistory(); }),
      mkBtn(busy ? '提交中...' : '提交追加', () => {
        if (busy || blocked || !stillOpen()) return;
        busy = true; subErr = ''; render();
        void options.submit({ confirmed: true, base_run_id: base, files: plan.accepted.map((a) => a.file), operation: 'append', allow_same_name: plan.conflicts.length > 0 }, stillOpen).then(
          () => { if (!stillOpen()) return; busy = false; render(); },
          (e: unknown) => { if (!stillOpen()) return; busy = false; if (typeof e === 'object' && e !== null && (e as { receiptUncertain?: unknown }).receiptUncertain === true) uncertain = true; subErr = e instanceof Error ? e.message : String(e); render(); },
        );
      }, 'primary', blocked),
      mkBtn('关闭', () => dialog.close()),
    );
    ns.push(act);
    body.replaceChildren(...ns);
  };
  render();
  dialog.show('追加文档', root);
  dialog.element.addEventListener('close', () => { active = false; }, { once: true });
  void api.runDocuments(base).then(
    (r) => { if (!stillOpen()) return; baseDocs = r.documents; loaded = true; dupOk = false; outOk = false; render(); },
    (e: unknown) => { if (!stillOpen()) return; loadErr = e instanceof Error ? e.message : String(e); render(); },
  );
}
