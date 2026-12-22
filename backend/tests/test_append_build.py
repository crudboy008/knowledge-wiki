"""通过隔离的正式 API 及构建工具验证增量候选。"""

from time import monotonic, sleep
from unittest import TestCase

from fastapi.testclient import TestClient



class AppendHTTPFixture(TestCase):
    @staticmethod
    def post(client: TestClient, key: str, *names: str, base: str | None = None, same: bool = False):
        data = {"confirmed": "true"}
        if base:
            data.update(operation="append", base_run_id=base)
        if same:
            data["allow_same_name"] = "true"
        return client.post("/api/v1/runs", data=data,
                           files=[("files", (name, "星桥在北厅办理。".encode())) for name in names],
                           headers={"Idempotency-Key": key, "X-Library-Id": "default"})

    def done(self, client: TestClient, response, status: str = "ready"):
        self.assertEqual(response.status_code, 202, response.text)
        run = response.json()["run_id"]
        deadline = monotonic() + 180
        while True:
            detail = client.get(f"/api/v1/runs/{run}").json()
            state = detail["run"]["status"]
            if state not in ("queued", "running") or monotonic() >= deadline:
                self.assertEqual(state, status, (detail["report"], detail["events"][-6:]))
                return run, detail
            sleep(0.05)



class AppendBuildTests(TestCase):
    def test_preparation_preserves_old_identifiers_and_separates_multiple_fragments(self) -> None:
        from backend.wiki.application.append_intake import prepare_append
        from backend.wiki.domain.materials import BuildSelection, SourceInput
        from backend.wiki.domain.preparation import prepare_batches, prepare_document
        from backend.wiki.infrastructure.append_base import DerivedBase
        from backend.wiki.infrastructure.material_files import SourceManifest

        existing = prepare_document("d0001", SourceInput("基版.md", "旧资料。".encode()))
        old = prepare_batches("r-base", (existing,))
        files = (SourceInput("新资料.md", ("补充内容。\n\n" * 15).encode()),
                 SourceInput("附件.md", "附件内容。".encode()))
        selection = BuildSelection(True, operation="append", base_run_id="r-base", files=files)
        base = DerivedBase("r-base", SourceManifest(run_id="r-base", confirmed=True, documents=()),
                           old.documents, old.batches, (), (), (), next_doc_number=5)

        def prepare(first: int):
            return prepare_batches("r-new", tuple(
                prepare_document(f"d{index:04d}", source, batch_chars=30)
                for index, source in enumerate(files, first)
            ), batch_chars=30)

        candidate = prepare_append(selection, base, prepare)
        self.assertEqual(candidate.inherited_batches, old.batches)
        self.assertEqual(tuple(doc.doc_id for doc in candidate.documents), ("d0001", "d0005", "d0006"))
        old_parts = {part.fragment_id for batch in old.batches for part in batch.fragments}
        new_parts = [part for batch in candidate.batches for part in batch.fragments]
        self.assertEqual({part.doc_id for part in new_parts}, {"d0005", "d0006"})
        self.assertEqual(len({part.fragment_id for part in new_parts}), len(new_parts))
        self.assertTrue(old_parts.isdisjoint(part.fragment_id for part in new_parts))
