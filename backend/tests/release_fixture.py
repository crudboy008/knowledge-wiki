"""仅为存储事务准备可复核的最小合成产物，从不用于真实构建。"""

from pathlib import Path

from backend.wiki.application.build_ports import ReleaseEvidence
from backend.wiki.domain.materials import PreparedRun, digest
from backend.wiki.infrastructure.material_files import json_bytes


def prepare_release(root: Path, run: PreparedRun) -> ReleaseEvidence:
    batches = tuple(batch.batch_id for batch in run.batches)
    fragments = frozenset(f.fragment_id for b in run.batches for f in b.fragments)
    agents = ("extractor", "resolver", "analyzer", "organizer")
    plan = {"steps": [
        {"id": role, "agent": role, "task": "仅用于持久化事务的合成计划",
         "inputs": batches if index in (0, 2) else (), "depends_on": agents[max(0, index - 1):index]}
        for index, role in enumerate(agents)
    ]}
    report = {"expected": len(fragments), "covered": len(fragments),
              "issues": [], "failures": [], "checks": ["事务夹具"]}
    files = {"plan.json": json_bytes(plan), "report.json": json_bytes(report)}
    cid = run.documents[0].citations[0].cid
    pages = []
    for key, title in (("_schema", "规范"), ("_index", "索引"), ("SKILL", "阅读指南"),
                       ("escalations", "风险清单"), ("entities/example", "合成主体")):
        path = f"wiki/{key}.md"
        link = key == "_index"
        fact = key == "entities/example"
        pages.append({
            "page_id": key.split("/")[-1], "title": title, "category": "实体" if fact else "说明",
            "aliases": [], "path": path, "source_doc_id": None, "links": ["example"] if link else [],
            "evidence": [{"cid": cid, "start": 2, "end": 2}] if fact else [],
        })
        body = "[[example]]" if link else f"合成主体 [{cid}]" if fact else "仅用于事务验证"
        files[path] = f"# {title}\n{body}\n".encode()
    files["pages.json"] = json_bytes({"run_id": run.run_id, "pages": pages})
    for name, content in files.items():
        path_obj = root / name
        path_obj.parent.mkdir(parents=True, exist_ok=True)
        path_obj.write_bytes(content)
    return ReleaseEvidence(run.run_id, fragments, fragments, batches,
                           {name: digest(value) for name, value in files.items()})
