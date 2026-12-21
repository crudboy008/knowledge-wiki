"""通过真实选材和规划预检比对两个网页的拆批。拦截后台构建，不启动模型。"""

import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from fastapi.testclient import TestClient

from backend.tests.test_product_policy import Offline
from backend.wiki.application.build_service import BuildService
from backend.wiki.domain.materials import PreparedRun
from backend.wiki.main import create_app
from backend.wiki.private_web import PrivateWebRoot
from backend.wiki.runtime.build_graph import BuildGraph


def materials() -> tuple[str, ...]:
    left = "甲\n"
    right = "乙\n"
    exact = "等" * 2999 + "\n"
    section = "# 记录\n\n" + ("字" * 1649 + "。") * 2 + "\n\n# 说明\n\n" + ("例" * 1649 + "。") * 2 + "\n"
    table = "项目 | 说明\n--- | ---\n" + "".join(f"{i} | {'说明' * 550}\n" for i in range(7))
    return (left, section, right, table, exact)

# 合成材料的迁移前实测边界。批内每项为资料序号、标准起止行，辅助表头另验。
LAYOUT = {
    3000: [[(2, 1, 5)], [(2, 6, 9)], [(4, 1, 5)], [(4, 6, 8)], [(4, 9, 9)],
           [(1, 1, 1), (3, 1, 1)], [(5, 1, 1)]],
    6000: [[(2, 1, 7)], [(4, 1, 8)], [(4, 9, 9)], [(1, 1, 1), (3, 1, 1), (5, 1, 1)]],
}


class ProductBatchingTests(TestCase):
    def submit(self, private: bool, override: int | None) -> PreparedRun:
        model = Offline()
        with (
            TemporaryDirectory() as tmp,
            patch.dict(os.environ),
            patch("backend.wiki.main.ApplicationModel", return_value=model),
            patch("backend.wiki.main.project_key", return_value=None),
            patch("scripts.bank_channel.PrivateWebChannel", return_value=model),
            patch.object(BuildService, "_build", return_value=None),
            patch.object(BuildGraph, "check_manifest", autospec=True, side_effect=BuildGraph.check_manifest) as check,
        ):
            root = Path(tmp).resolve()
            os.environ.pop("WIKI_BATCH_CHARS", None)
            if private:
                web = PrivateWebRoot(root / "合成") if override is None else PrivateWebRoot(root / "合成", override)
                app = create_app(private_web=web)
            else:
                if override is not None:
                    os.environ["WIKI_BATCH_CHARS"] = str(override)
                app = create_app(data_dir=root, sample_root=root / "unused")
            with TestClient(app, base_url="http://127.0.0.1") as client:
                response = client.post("/api/v1/runs", headers={"Idempotency-Key": "mix"}, data={"confirmed": "true"},
                                       files=[("files", (f"{i}.md", body.encode(), "text/markdown"))
                                              for i, body in enumerate(materials(), 1)])
                self.assertEqual(response.status_code, 202, response.text)
                check.assert_called_once()
                graph, run = check.call_args.args
                assert isinstance(run, PreparedRun)
                planned = json.loads(graph._planning_task(run))
                self.assertEqual(planned["batches"], [
                    {"batch_id": f"b{i:04d}", "path": f"batches/b{i:04d}/"} for i in range(1, len(run.batches) + 1)
                ])
                self.assertEqual(model.calls, 0)
                return run

    def test_defaults_and_explicit_match_preserve_every_piece(self) -> None:
        for size in (3000, 6000):
            with self.subTest(target=size):
                run = self.submit(size == 6000, None)
                other = self.submit(size != 6000, size)
                self.assertEqual(other.documents, run.documents)
                self.assertEqual(other.batches, run.batches)
                self.assertEqual([[(f.doc_id, f.start, f.end) for f in b.fragments] for b in run.batches],
                                 [[(f"d{i:04d}", a, b) for i, a, b in batch] for batch in LAYOUT[size]])
                for doc, text in zip(run.documents, materials(), strict=True):
                    self.assertEqual(doc.batch_chars, size)
                    parts = [f for batch in run.batches for f in batch.fragments if f.doc_id == doc.doc_id]
                    self.assertEqual([cid for f in parts for cid in f.citation_ids], [c.cid for c in doc.citations])
                    self.assertEqual("".join(text[f.char_start:f.char_end] for f in parts), text)
                    offset = 0
                    for i, f in enumerate(parts, 1):
                        self.assertEqual((f.segment, f.segment_count, f.char_start), (i, len(parts), offset))
                        offset = f.char_end
                        self.assertEqual(f.context, ((1, 2),) if doc.doc_id == "d0004" and i > 1 else ())
                    self.assertEqual(offset, len(text))
