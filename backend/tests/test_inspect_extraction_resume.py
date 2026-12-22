"""仅用合成档案核对未结请求、计划、已交卷批和有效页断点。"""

import hashlib
import json
import sqlite3
import unittest
from contextlib import closing, redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock

from backend.wiki.domain.materials import SourceInput, digest
from backend.wiki.domain.preparation import prepare_batches, prepare_document
from backend.wiki.infrastructure.material_files import json_bytes, write_preparation, write_snapshots
from backend.wiki.infrastructure.resolver_resume import _inspect
from backend.wiki.model_route import ROUTE_LABEL
from backend.wiki.runtime.files import PageInfo, PageSnapshot
from backend.wiki.runtime.knowledge_editor import header
from backend.wiki.runtime.knowledge_files import WIKI_DIRS
from backend.wiki.runtime.knowledge_pages import candidate_bytes, initial_pages

_RUN = "r-" + "1" * 32
_SENSITIVE = "敏感标记不应出现在输出"
_SCHEMAS = Path(__file__).resolve().parents[1] / "wiki/infrastructure"


class InspectExtractionResumeTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.database = self.root / "data/knowledge.sqlite"
        self.source = self.root / "data/runs" / _RUN
        self.audit = self.root / "audit"
        self.audit.mkdir()
        documents = tuple(
            prepare_document(f"d{number:04d}", SourceInput(f"{_SENSITIVE}{number}.md", "合成正文。".encode()),
                             batch_chars=5)
            for number in range(1, 4)
        )
        self.prepared = prepare_batches(_RUN, documents, batch_chars=5)
        self.assertEqual(tuple(b.batch_id for b in self.prepared.batches), ("b0001", "b0002", "b0003"))
        write_snapshots(self.source, self.prepared)
        source_digest, batch_digest = write_preparation(self.source, self.prepared)
        self.write_trace()
        with closing(sqlite3.connect(self.database)) as db, db:
            for name in ("knowledge_schema.sql", "conversation_schema.sql", "maintenance.sql"):
                db.executescript((_SCHEMAS / name).read_text(encoding="utf-8"))
            db.execute("INSERT INTO runs(run_id,status,created_at,finished_at) VALUES(?,'failed','first','last')", (_RUN,))
            db.execute("INSERT INTO run_packages VALUES(?,'yes',?,?,?)", (_RUN, ROUTE_LABEL, source_digest, batch_digest))
            db.executemany(
                "INSERT INTO documents VALUES(?,?,?,?,?)",
                [(_RUN, d.doc_id, d.source.display_name, None, digest(d.source.zh_bytes)) for d in documents],
            )
            db.executemany(
                "INSERT INTO citations(run_id,cid,doc_id,line_start,line_end,original_location) VALUES(?,?,?,?,?,?)",
                [(_RUN, c.cid, d.doc_id, c.zh[0], c.zh[1], None) for d in documents for c in d.citations],
            )
            db.executemany(
                "INSERT INTO build_dispatches(request_key,charge_id,run_id,library_id,agent,batch,attempt,"
                "round_number,physical_attempt,session_digest,input_hold,output_hold,state,transport_ended) "
                "VALUES(?,?,?,'default','extractor',?,?,?,1,?,0,0,?,1)",
                [(f"private-request-{i}", f"charge-{i}", _RUN, batch, attempt, turn, f"s{i}", state)
                 for i, (batch, attempt, turn, state) in enumerate(
                     (("b0001", 1, 8, "settled"), ("b0002", 1, 11, "sent"),
                      ("b0002", 2, 3, "sent"), ("b0003", 1, 1, "conflict")), 1)],
            )
        (self.audit / "代理终态.jsonl").write_bytes(json_bytes({
            "编号": "private-request-2", "已核实终态": True, "route_id": "sensitive-route", "status": 503,
        }).replace(b"\n", b"").strip() + b"\n")

    def write_trace(self) -> None:
        ids = [batch.batch_id for batch in self.prepared.batches]
        roles = ["extractor", "resolver", "analyzer", "organizer"]
        plan = {"steps": [
            {"id": role, "agent": role, "inputs": ids if role in ("extractor", "analyzer") else [],
             "depends_on": roles[max(0, index - 1):index], "task": _SENSITIVE}
            for index, role in enumerate(roles)
        ]}
        (self.source / "plan.json").write_bytes(json_bytes(plan))
        events: list[dict[str, object]] = [
            {"agent": "builder", "status": "running"},
            {"agent": "extractor", "batch": ids[0], "attempt": 1, "batch_state": "succeeded", "status": "running"},
            {"agent": None, "status": "failed"},
        ]
        trace: list[tuple[str, dict[str, object]]] = [
            ("构建请求", {"confirmed": True}),
            ("规划通过", {"plan": plan}),
        ]
        pages = initial_pages(general_materials=True)
        page = PageInfo("synthetic-edit", "entities", "合成候选页")
        pages[page.id] = PageSnapshot(page, header(page) + ("", _SENSITIVE), ())
        hashes: dict[str, str] = {}
        wiki = self.source / "wiki"
        for directory in WIKI_DIRS:
            (wiki / directory).mkdir(parents=True, exist_ok=True)
        for path, content in candidate_bytes(pages).items():
            (wiki / path).write_bytes(content)
            record_path = f"wiki/{path.as_posix()}"
            hashes[record_path] = digest(content)
            data: dict[str, object] = {
                "path": record_path, "before_sha256": None, "after": content.decode(),
                "after_sha256": hashes[record_path],
            }
            if path.stem == page.id:
                data.update(agent="extractor", batch=ids[1], attempt=1, call_id=_SENSITIVE)
            trace.append(("文件变更", data))
        fragments = [f.fragment_id for f in self.prepared.batches[0].fragments]
        scope = {"agent": "extractor", "batch": ids[0], "attempt": 1}
        trace.extend([
            ("实际派发", scope),
            ("工具回执", {**scope, "tool": "finish", "result": {"ok": True, "data": {"fragments": fragments, "pages": [], "issues": []}}}),
            ("尝试完成", scope),
            ("阶段汇合", {"agent": "extractor", "status": "failed", "expected": ids, "completed": [ids[0]]}),
            ("程序核对", {"snapshot": hashes, "checked": [], "extracted": fragments, "report": {"issues": []}}),
            ("构建终态", {"status": "failed"}),
        ])
        (self.source / "records").mkdir()
        trace_rows: list[dict[str, object]] = [{"kind": kind, "data": data} for kind, data in trace]
        for archive_name, rows in (("events.jsonl", events), ("records/trace.jsonl", trace_rows)):
            (self.source / archive_name).write_text("".join(
                json.dumps({"run_id": _RUN, "seq": i, **row}, ensure_ascii=False) + "\n"
                for i, row in enumerate(rows, 1)
            ), encoding="utf-8")

    def test_preview_blocks_but_diagnosis_distinguishes_verified_batches_and_requests(self) -> None:
        store = Mock()
        store.find_run.return_value = SimpleNamespace(status="failed", finished_at="last")
        store.path.return_value = self.source
        with closing(sqlite3.connect(self.database)) as db:
            db.row_factory = sqlite3.Row
            preview, prepared = _inspect(store, db, "default", _RUN, Mock(), "preview", self.audit)
        self.assertIsNone(prepared)
        self.assertFalse(preview["eligible"])
        self.assertIsNone(preview["reused_batches"])
        self.assertEqual(preview["delivery_status"], "uncertain")
        store._sources.assert_not_called()

        from scripts.inspect_extraction_resume import main

        before = {p.relative_to(self.root): hashlib.sha256(p.read_bytes()).hexdigest()
                  for p in self.root.rglob("*") if p.is_file()}
        stdout, stderr = StringIO(), StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            self.assertEqual(main(["--root", str(self.root), "--run", _RUN]), 0)
        self.assertEqual(stderr.getvalue(), "")
        self.assertNotIn(_SENSITIVE, stdout.getvalue())
        self.assertNotIn(_RUN, stdout.getvalue())
        self.assertNotIn("sensitive-route", stdout.getvalue())
        self.assertNotIn("private-request", stdout.getvalue())
        result = json.loads(stdout.getvalue())
        self.assertEqual(result["计划核验"], "通过")
        self.assertEqual(result["整体请求核对"], "未通过")
        self.assertEqual(result["本地核实已交卷批数"], 1)
        self.assertEqual(result["批次"][1]["现存可恢复页数"], 1)
        self.assertEqual(result["批次"][1]["末笔模型轮次"], 3)
        self.assertEqual(result["批次"][1]["待核中可证实终态数"], 1)
        self.assertEqual(result["批次"][1]["仍未核清数"], 1)
        self.assertEqual(result["批次"][2]["仍未核清数"], 1)
        after = {p.relative_to(self.root): hashlib.sha256(p.read_bytes()).hexdigest()
                 for p in self.root.rglob("*") if p.is_file()}
        self.assertEqual(before, after)

    def test_damaged_plan_does_not_echo_model_text_or_infer_reuse(self) -> None:
        from scripts.inspect_extraction_resume import main

        (self.source / "plan.json").write_text(_SENSITIVE, encoding="utf-8")
        stdout = StringIO()
        with redirect_stdout(stdout):
            self.assertEqual(main(["--root", str(self.root), "--run", _RUN]), 0)
        self.assertNotIn(_SENSITIVE, stdout.getvalue())
        result = json.loads(stdout.getvalue())
        self.assertEqual(result["计划核验"], "未通过")
        self.assertIsNone(result["本地核实已交卷批数"])
        self.assertTrue(all(batch["现存可恢复页数"] is None for batch in result["批次"]))

    def test_duplicate_route_remains_uncertain_when_one_claim_fails_ledger_checks(self) -> None:
        from scripts.inspect_extraction_resume import main

        terminal = self.audit / "代理终态.jsonl"
        with terminal.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps({
                "编号": "private-request-3", "已核实终态": True, "route_id": "sensitive-route",
                "status": 503, "in": 0,
            }, ensure_ascii=False) + "\n")
        for label, tokens, stamp in (("计量冲突", 99, None), ("登记戳冲突", None, "mismatch")):
            with self.subTest(label=label):
                with closing(sqlite3.connect(self.database)) as db, db:
                    db.execute("UPDATE build_dispatches SET input_tokens=?,terminal_stamp=? WHERE request_key=?",
                               (tokens, stamp, "private-request-3"))
                output = StringIO()
                with redirect_stdout(output):
                    self.assertEqual(main(["--root", str(self.root), "--run", _RUN]), 0)
                result = json.loads(output.getvalue())
                self.assertEqual(result["整体请求核对"], "未通过")
                self.assertEqual(result["批次"][1]["待核中可证实终态数"], 0)
                self.assertEqual(result["批次"][1]["仍未核清数"], 2)
                self.assertNotIn("sensitive-route", output.getvalue())

    def test_redundant_plan_in_progress_must_agree(self) -> None:
        from scripts.inspect_extraction_resume import main

        path = self.source / "events.jsonl"
        rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
        rows[0]["plan"] = {"steps": [_SENSITIVE]}
        path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
        output = StringIO()
        with redirect_stdout(output):
            self.assertEqual(main(["--root", str(self.root), "--run", _RUN]), 0)
        result = json.loads(output.getvalue())
        self.assertEqual(result["计划核验"], "未通过")
        self.assertIsNone(result["本地核实已交卷批数"])
        self.assertNotIn(_SENSITIVE, output.getvalue())

    def test_invalid_root_is_not_created_and_error_is_redacted(self) -> None:
        from scripts.inspect_extraction_resume import main

        absent = self.root / _SENSITIVE
        stdout, stderr = StringIO(), StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            self.assertEqual(main(["--root", str(absent), "--run", _RUN]), 2)
        self.assertNotIn(_SENSITIVE, stdout.getvalue() + stderr.getvalue())
        self.assertFalse(absent.exists())
