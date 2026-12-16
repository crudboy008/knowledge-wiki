"""P2 与 P3 的本机衔接验证。使用临时目录，禁止接入模型与发布。"""

from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock

from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend.wiki.api.material_routes import material_router
from backend.wiki.application.material_intake import MaterialIntake
from backend.wiki.application.build_ports import Progress
from backend.wiki.domain.materials import PreparedRun, digest
from backend.wiki.infrastructure.builtin_materials import load_builtin_samples
from backend.wiki.infrastructure.knowledge_store import KnowledgeStore
from backend.wiki.runtime.files import Document, Evidence, FileTools, Fragment, RuntimeContext, Span
from backend.wiki.runtime.protocol import RuntimeFailure, tool_content
from backend.wiki.runtime.knowledge import KnowledgeWorker
from backend.wiki.runtime.loop import ToolLoop
from backend.wiki.runtime.schema import ReadLines

from .check_samples import ROOT


def check_reads(run: PreparedRun, directory: Path) -> None:
    async def reject_event(progress: Progress) -> None:
        raise AssertionError("校验选材时不应产生任何真实构建事件")

    loop = Mock(spec=ToolLoop)
    worker = KnowledgeWorker(loop, run, directory / "text", directory / "wiki", reject_event)
    audit = worker.audit()
    assert not audit.extracted and not audit.checked and not audit.digests
    assert any("中文标准文本" in check for check in audit.checks)
    assert not loop.mock_calls
    documents = tuple(Document(
        doc.doc_id, run.run_id, Path(doc.doc_id + ".txt"),
        tuple(Fragment(part.fragment_id, batch.batch_id, Span(part.start, part.end),
                       tuple(Span(*pair) for pair in part.context))
              for batch in run.batches for part in batch.fragments if part.doc_id == doc.doc_id),
        tuple(Evidence(c.cid, Span(*c.zh)) for c in doc.citations),
        source_digest=digest(doc.text.encode("utf-8")),
    ) for doc in run.documents)
    all_visible: set[str] = set()
    sizes: list[int] = []  # 逐片工具结果嵌入外层请求后的实际 UTF-8 字节数，不含两侧引号
    for batch in run.batches:
        assert len(batch.fragments) == 1
        context = RuntimeContext("extractor", run.run_id, True, batch.batch_id)
        tools = FileTools(context, raw_root=directory / "text", documents=documents)
        tools.begin()
        visible: set[str] = set()
        for part in batch.fragments:
            request = ReadLines(scope="raw", target=part.doc_id, start=part.start, end=part.end)
            read = tools.execute(request, lambda: None).data
            content = tool_content({"ok": True, "data": read})
            sizes.append(len(tool_content(content).encode("utf-8")) - 2)
            assert sizes[-1] <= 24 * 1024
            doc = next(d for d in run.documents if d.doc_id == part.doc_id)
            assert read["lines"] == doc.text.splitlines()[part.start - 1:part.end]
            assert read["citations"] == list(part.citation_ids)
            assert read["evidence"] == [
                {"citation_id": c.cid, "start": c.zh[0], "end": c.zh[1]}
                for c in doc.citations if c.cid in part.citation_ids
            ]
            visible.update(part.citation_ids)
        assert visible == {cid for part in batch.fragments for cid in part.citation_ids}
        assert all_visible.isdisjoint(visible)
        all_visible.update(visible)
        other = next((b.fragments[0] for b in run.batches if b != batch), None)
        if other:
            try:
                tools.execute(ReadLines(scope="raw", target=other.doc_id, start=other.start,
                                        end=other.end), lambda: None)
            except RuntimeFailure as error:
                assert error.code == "FORBIDDEN"
            else:
                raise AssertionError("提取角色能读取其他批次")
    assert all_visible == {c.cid for doc in run.documents for c in doc.citations}
    print("受限工具读回中文原文并核对证据", len(all_visible), "条，批次数", len(run.batches))
    print("逐批完整读片回填字节", sizes, "最大值", max(sizes))


def check_intake(root: Path) -> None:
    store = KnowledgeStore(root)
    try:
        service = MaterialIntake(store, load_builtin_samples(ROOT))
        accepted: list[str] = []
        app = FastAPI()
        app.include_router(material_router(service, accepted.append))
        with TestClient(app) as client:
            catalog = client.get("/api/v1/samples").json()
            assert len(catalog) == 1 and len(catalog[0]["documents"]) == 3
            path = "/api/v1/runs"
            key = {"Idempotency-Key": "preflight"}
            form = {"sample_id": (None, catalog[0]["sample_id"]), "confirmed": (None, "true")}
            assert client.post(path, headers=key, files={"sample_id": (None, "demo")}).status_code == 403
            assert not accepted
            first = client.post(path, headers=key, files=form)
            assert first.status_code == 202 and accepted == [first.json()["run_id"]]
            duplicate = client.post(path, headers=key, files=form)
            assert duplicate.json() == first.json() and len(accepted) == 1
            other = client.post(path, headers={"Idempotency-Key": "other"}, files=form)
            assert other.status_code == 409 and other.json()["code"] == "BUSY"
            run = service.start(accepted[0])
            check_reads(run, store.path(accepted[0]))
    finally:
        store.close()
    reopened = KnowledgeStore(root)
    try:
        assert reopened.get_run(accepted[0]).status == "failed"
        print("未确认拒绝、幂等、单次占用、重启未发布和失败收尾均通过")
    finally:
        reopened.close()


if __name__ == "__main__":
    if not __debug__:
        raise SystemExit("验收需要启用断言")
    with TemporaryDirectory() as temporary:
        check_intake(Path(temporary))
