"""恢复仅重建原增量输入，检验基版、派生清单与有效后继的身份。"""

from unittest import TestCase

from backend.tests import test_maintenance_flow
from backend.wiki.domain.materials import BuildError, BuildSelection, SourceInput, digest
from backend.wiki.infrastructure.material_files import json_bytes
from backend.wiki.infrastructure.maintenance import restore_append
from backend.wiki.infrastructure.material_files import preparation_bytes


class IncrementalResumeTests(TestCase):
    def test_resume_keeps_original_append_input_and_rejects_stale_base(self) -> None:
        fixture = test_maintenance_flow.MaintenanceFlowTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        base = fixture.ready("base", "旧登记名.md")
        table_path = fixture.root / "original-names.json"
        table_path.write_bytes(json_bytes({"version": 1, "documents": [{
            "run_id": base, "doc_id": "d0001", "name": "旧登记名.md",
            "sha256": digest("仅用于合成测试。".encode()), "original_name": "实际原件.md",
        }]}))
        fixture.store.original_names_table = table_path
        conflict = BuildSelection(True, operation="append", base_run_id=base,
                                  files=(SourceInput("实际原件.md", "合成冲突。".encode()),))
        with self.assertRaises(BuildError) as error:
            fixture.intake.accept(conflict, "conflict")
        self.assertEqual(error.exception.code, "SAME_NAME_CONFLICT")
        selection = BuildSelection(True, operation="append", base_run_id=base,
                                   files=(SourceInput("补充甲.md", "第一份补充。".encode()),
                                          SourceInput("补充乙.md", "第二份补充。".encode())))
        source = fixture.intake.start(fixture.intake.accept(selection, "append").run.run_id)
        with fixture.store.transaction() as db:
            manifest, raw = fixture.store._sources(db, source.run_id)
            restored = restore_append(fixture.store, db, "default", source.run_id, source.run_id, manifest, raw)
            self.assertIsNotNone(restored)
            assert restored is not None
            self.assertEqual(preparation_bytes(restored), preparation_bytes(source))
            self.assertEqual(restored.documents[0].source.display_name, "实际原件.md")
            self.assertEqual(manifest.documents[0].name, "实际原件.md")
            original_manifest, _ = fixture.store.published_sources(db, base)
            self.assertEqual(original_manifest.documents[0].name, "旧登记名.md")
            self.assertEqual({part.doc_id for batch in restored.batches for part in batch.fragments},
                             {"d0002", "d0003"})
            self.assertEqual({part.doc_id for batch in restored.inherited_batches for part in batch.fragments},
                             {"d0001"})
            db.execute("UPDATE run_derivations SET selection='[]' WHERE run_id=?", (source.run_id,))
            with self.assertRaises(ValueError):
                restore_append(fixture.store, db, "default", source.run_id, "preview", manifest, raw)
            db.execute("UPDATE libraries SET current_run_id=NULL WHERE library_id='default'")
            with self.assertRaises(BuildError) as stale:
                restore_append(fixture.store, db, "default", source.run_id, "preview", manifest, raw)
            self.assertEqual(stale.exception.code, "STATE_CHANGED")


def _integration_dependencies():
    import json
    from collections.abc import AsyncIterator
    from pathlib import Path
    from tempfile import TemporaryDirectory
    from unittest.mock import patch

    from fastapi.testclient import TestClient
    from backend.tests.test_append_acceptance import AppendModel
    from backend.tests.test_append_build import AppendHTTPFixture
    from backend.wiki.main import create_app
    from backend.wiki.private_web import PrivateWebRoot
    from backend.wiki.runtime.archive import current_request, record_transport
    from backend.wiki.runtime.protocol import ModelReply, ModelRequest, RuntimeFailure

    class InterruptedAppend(AppendModel):
        interrupt = False
        interruptions = 0

        async def receive(self, request: ModelRequest) -> AsyncIterator[ModelReply]:
            task = json.loads(str(request.messages[1]["content"]))
            if (self.interrupt and request.role == "extractor"
                    and task["原文目录"] == "batches/b0003/"):
                physical = current_request.get()
                assert physical is not None
                self.interruptions += 1
                record_transport("渠道确认回执", state="上游终态已核实", channel_request=physical.request_key,
                                 receipt={"route_id": 73 + self.interruptions, "status": 503, "in": 0, "out": 0})
                raise RuntimeFailure("UPSTREAM_ERROR")
            async for reply in super().receive(request):
                yield reply

    return Path, TemporaryDirectory, patch, TestClient, AppendHTTPFixture, create_app, PrivateWebRoot, InterruptedAppend


class IncrementalResumeHTTPTests(TestCase):
    def test_resume_replays_completed_extractors_and_keeps_publish_manual(self) -> None:
        Path, TemporaryDirectory, patch, TestClient, fixture, create_app, PrivateWebRoot, Model = (
            _integration_dependencies()
        )
        model = Model()
        call = fixture(methodName="runTest")
        with (
            TemporaryDirectory() as directory,
            patch("backend.wiki.main.application_connection", return_value=None),
            patch("os.fsync", return_value=None),
            patch("backend.wiki.main.ApplicationModel", return_value=model),
            TestClient(create_app(private_web=PrivateWebRoot(Path(directory) / "合成", batch_chars=14)),
                       base_url="http://127.0.0.1") as client,
        ):
            base, _ = call.done(client, call.post(client, "base", "在用资料.md"))
            model.interrupt = True
            interrupted, before = call.done(
                client, call.post(client, "append", "甲.md", "乙.md", base=base), "failed",
            )
            succeeded = [event["batch"] for event in before["events"]
                         if event["agent"] == "extractor" and event.get("batch_state") == "succeeded"]
            self.assertEqual(succeeded, ["b0002"])
            model.interrupt = False
            model.append_requests.clear()
            headers = {"X-Library-Id": "default"}
            url = f"/api/v1/runs/{interrupted}"
            preview = client.get(url + "/resume-preview", headers=headers).json()
            self.assertTrue(preview["eligible"], preview)
            self.assertEqual(preview["reused_batches"], 1)
            response = client.post("/api/v1/runs", headers={**headers, "Idempotency-Key": "continue"},
                                   files={"resume_run_id": (None, interrupted)}, data={
                                       "confirmed": "true", "resume_stage": "extractor",
                                       "preview_digest": preview["preview_digest"],
                                   })
            resumed, output = call.done(client, response)
            self.assertEqual(output["run"]["base_run_id"], base)
            self.assertNotIn(("extractor", "batches/b0002/"), model.append_requests)
            self.assertIn(("extractor", "batches/b0003/"), model.append_requests)
            self.assertEqual(output["report"]["append"]["new_doc_ids"], ["d0002", "d0003"])
            self.assertEqual(client.get(url).json()["run"], before["run"])
            row = client.get("/api/v1/libraries").json()[0]
            self.assertEqual(row["current_run_id"], base)
            self.assertEqual(row["candidate_run_ids"], [resumed])
            switch = client.patch("/api/v1/libraries/default",
                                  json={"current_run_id": resumed, "expected_current_run_id": base})
            self.assertEqual(switch.status_code, 200, switch.text)
