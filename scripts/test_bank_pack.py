"""通用评测包校验与本机已发布库离线贯通。临时目录内模拟问答，禁止启动服务或裁判。"""

import asyncio
import hashlib
import json
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from typing import Any
from unittest.mock import patch

import httpx

from backend.wiki.infrastructure.build_repository import BuildRepository
from backend.wiki.infrastructure.knowledge_store import KnowledgeStore
from backend.wiki.model_route import ROOT
from scripts import bank_eval, bank_judge, bank_pack_report, bank_run
from scripts.bank_evidence import COLUMNS, attach_evidence, question_digest
from scripts.bank_pack import load_pack
from scripts.bank_report_v2 import write_report

SUITE = ROOT / "benchmarks/银行制度50份305题"
PUBLISHED = ROOT / "artifacts/evaluations" / SUITE.name / "新版构建-第3次/整理接续/data"


class PackTest(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        (self.root / "制度").mkdir()
        (self.root / "制度/D1_样例.md").write_text("样例正文", encoding="utf-8")
        (self.root / "规则.md").write_text("样例评分规则", encoding="utf-8")
        self.question = {"案例编号": "Q-1", "测试问题": "如何办理？"}
        self.score: dict[str, Any] = {"案例编号": "Q-1", "题库记录": {**self.question, "预期答案": "请查制度"},
                                      "正文核对": [{"文档": "D1_样例.md", "行号": 1, "原文": "样例正文"}]}
        self.write_package()

    def write_package(self) -> None:
        for name, row in (("题目", self.question), ("判卷", self.score)):
            bank_run._write_bytes(self.root / name, json.dumps(row).encode())
        self.spec = {"格式版本": 1, "正文目录": "制度", "盲测问题": "题目", "逐题评分包": "判卷", "裁判手册": "规则.md",
                     "文件指纹": {p.relative_to(self.root).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
                              for p in self.root.rglob("*") if p.is_file() and p.name != "评测包.json"}}
        bank_run._write(self.root / "评测包.json", self.spec)

    def test_one_question_no_group_and_changed_files(self) -> None:
        data = load_pack(self.root)
        self.assertEqual(data.questions, {"Q-1": self.question["测试问题"]})
        self.assertEqual(data.scores["Q-1"]["建议组别"], "默认组")
        (self.root / "制度/混入.md").touch()
        with self.assertRaisesRegex(ValueError, "正文目录"):
            load_pack(self.root)
        (self.root / "规则.md").write_text("已修改", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "指纹"):
            load_pack(self.root)

    def test_integrity_even_with_new_hashes(self) -> None:
        self.score["正文核对"][0]["行号"] = 2
        self.write_package()
        with self.assertRaisesRegex(ValueError, "正文行"):
            load_pack(self.root)
        self.score["正文核对"] = []
        self.score["题库记录"]["测试问题"] = "同题号不同题干"
        self.write_package()
        with self.assertRaisesRegex(ValueError, "题干"):
            load_pack(self.root)
        self.question["答案"] = "不可泄露"
        self.write_package()
        with self.assertRaisesRegex(ValueError, "盲题只能"):
            load_pack(self.root)

    def test_duplicate_and_unsafe_paths(self) -> None:
        path = self.root / "题目"
        path.write_bytes(path.read_bytes() + b"\n" + path.read_bytes())
        spec = bank_run._read(self.root / "评测包.json")
        spec["文件指纹"]["题目"] = bank_judge.digest(path)
        bank_run._write(self.root / "评测包.json", spec)
        with self.assertRaisesRegex(ValueError, "重复题号"):
            load_pack(self.root)
        spec["文件指纹"]["../外部"] = "0" * 64
        bank_run._write(self.root / "评测包.json", spec)
        with self.assertRaisesRegex(ValueError, "路径越界"):
            load_pack(self.root)

    def test_rejects_missing_or_stale_evidence(self) -> None:
        header = "\t".join(COLUMNS) + "\n"
        digest = question_digest(self.score["题库记录"])
        valid = f"Q-1\t{digest}\tD1:1\t样例条款\n"
        for record in ("", valid * 2, valid.replace(digest, "旧摘要"), valid.replace("D1:1", ""),
                       valid.replace("D1:1", "D1:2"), valid.replace("D1:1", "D1:1 D1:1"),
                       valid.replace("D1:1", "?").replace("样例条款", "")):
            with self.subTest(record=record), self.assertRaises(ValueError):
                attach_evidence((header + record).encode(), {"Q-1": self.score.copy()}, {"D1_样例.md": ["样例正文"]})
        suite = load_pack(self.root)
        dest = self.root / "未启动"
        with patch.object(bank_eval, "_validate_root"), patch.object(bank_eval, "_serve") as serve, \
                patch.object(httpx, "Client") as client:
            with self.assertRaisesRegex(ValueError, "Q-1"):
                asyncio.run(bank_eval.execute(dest, suite, None, False))
            with self.assertRaisesRegex(ValueError, "Q-1"):
                bank_run.run("http://127.0.0.1:1", dest, suite=suite)
            serve.assert_not_called()
            client.assert_not_called()
            self.assertFalse(dest.exists())

    def test_real_decisions_separate_alternatives_and_pending(self) -> None:
        cards = load_pack(SUITE).scores
        self.assertEqual({k for k, v in cards.items() if v.get("待复核原因")}, {"SIM-011", "VER-015", "VER-037"})
        for key, sizes in (("BF-006", [3]), ("BF-012", [1, 1]), ("LR-098", [2, 4])):
            self.assertEqual([len(g["sources"]) for g in cards[key]["必要证据组"]], sizes)
        self.assertEqual([(g["sources"][0]["document"], g["sources"][0]["start"])
                          for g in cards["BF-012"]["必要证据组"]], [("A04", 48), ("A02", 48)])

    def test_resume_blocks_before_service_and_rejects_linked_database(self) -> None:
        suite = load_pack(SUITE)
        with tempfile.TemporaryDirectory(dir=self.root.parent) as tmp:
            dest = Path(tmp).resolve()
            (dest / "data").mkdir()
            with patch.object(bank_eval, "BANK_EVAL", True), patch.object(bank_eval, "OUTPUT", dest.parent), \
                    patch.object(bank_eval, "prepare") as prepare, patch.object(bank_eval, "_serve") as serve:
                with bank_run._lock(dest), self.assertRaises(bank_run.EvaluationPaused):
                    asyncio.run(bank_eval.execute(dest, suite, None, True))
                prepare.assert_not_called()
                serve.assert_not_called()
                (dest / "data/knowledge.sqlite").hardlink_to(self.root / "规则.md")
                with self.assertRaisesRegex(ValueError, "独立文件"):
                    asyncio.run(bank_eval.execute(dest, suite, None, True))
                prepare.assert_not_called()

    def test_real_benchmarks_read_from_manifests(self) -> None:
        for name, count, size in ((SUITE.name, 305, 50), ("银行制度14份81题", 81, 14)):
            with self.subTest(name=name):
                suite = load_pack(SUITE.parent / name)
                self.assertEqual(len(suite.questions), count)
                self.assertEqual(len(suite.documents), size)
                self.assertEqual(suite.questions.keys(), suite.scores.keys())

    @unittest.skipUnless((PUBLISHED / "knowledge.sqlite").is_file(), "缺少本机的独立发布档案")
    def test_published_copy_all_questions_to_judge_inputs(self) -> None:
        suite = load_pack(SUITE)
        target = self.root / "本轮"
        target.mkdir()
        original = bank_judge.digest(PUBLISHED / "knowledge.sqlite")
        version = bank_eval.copy_published(PUBLISHED, target / "data", suite)
        with closing(KnowledgeStore(target / "data")) as store:
            detail = BuildRepository(store).detail(version)
            pages = json.loads((store.path(version) / "pages.json").read_bytes())["pages"]
            with store.transaction() as conn:
                registered = {cid: (doc, first, last) for cid, doc, first, last in conn.execute(
                    "SELECT cid,doc_id,line_start,line_end FROM citations WHERE run_id=?", (version,)
                )}
        # 由已发布页面反查两地原文第 48 行，使用真实引证编号与标准行，独立于题包的分组。
        (target / "问答查读").mkdir()
        cases = iter(suite.questions)
        submitted: list[str] = []
        sessions: set[str] = set()

        def handle(request: httpx.Request) -> httpx.Response:
            path = request.url.path.removeprefix("/api/v1")
            if request.method == "GET" and path == f"/runs/{version}":
                return httpx.Response(200, json=detail)
            self.assertEqual(request.method, "POST")
            data = json.loads(request.content)
            if path == "/chats":
                self.assertEqual(data, {"run_id": version})
                chat = f"c{len(sessions)}"
                sessions.add(chat)
                return httpx.Response(201, json={"chat_id": chat, "run_id": version})
            chat = f"c{len(submitted)}"
            self.assertIn(chat, sessions)
            self.assertEqual(path, f"/chats/{chat}/turns")
            self.assertEqual(set(data), {"question"})
            submitted.append(data["question"])
            case = next(cases)
            hits, mappings, reads, cited = [], [], [], []
            if case == "BF-012":
                sources = bank_run._read(target / "来源映射.json")["资料"]
                for code in ("A04", "A02"):
                    doc_id = next(d for d, s in sources.items() if s["制度编号"] == code)
                    self.assertFalse(sources[doc_id]["标准行到原文的行列映射"])
                    page, ref = next((p, e) for p in pages if p["source_doc_id"] == doc_id
                                     for e in p["evidence"] if registered[e["cid"]] == (doc_id, 48, 48))
                    start, end = ref["start"], ref["end"]
                    lines = (target / "data/runs" / version / page["path"]).read_text("utf8").splitlines()
                    pos = {"编号": ref["cid"], "资料编号": doc_id, "中文起行": 48, "中文末行": 48}
                    hits.append({"页面": page["page_id"], "行号": start, "末行": end})
                    mappings.append({"资源编号": page["page_id"], "命中起行": start, "命中末行": end, "证据": [pos]})
                    reads.append({"事件": "工具", "工具": "read_lines", "成功": True, "页面": page["page_id"],
                                  "实际起行": start, "实际末行": end, "正文": lines[start - 1:end], "原文定位": [pos],
                                  "行段引证": [{"编号": ref["cid"], "起行": start, "末行": end}]})
                    if code == "A04":
                        cited.append({"cid": ref["cid"], "doc_id": doc_id, "zh": {"start": 48, "end": 48}})
            events = [
                {"事件": "开始", "案例编号": case, "版本编号": version, "会话编号": chat,
                 "执行流编号": f"s-{chat}", "会话轮次": 1, "侧": "wiki"},
                {"事件": "工具", "工具": "search", "成功": True, "命中数": len(hits), "命中": hits, "命中证据": mappings},
                *reads, {"事件": "终态", "状态": "done", "最终引用编号": [c["cid"] for c in cited]},
            ]
            (target / "问答查读" / f"{case}.jsonl").write_text("".join(
                json.dumps(dict(e, 事件号=i, 追踪号=chat)) + "\n" for i, e in enumerate(events, 1)
            ), encoding="utf8")
            return httpx.Response(202, json={
                "chat_id": chat, "turn_no": 1, "question": data["question"], "raw": None,
                "wiki": {"mode": "wiki", "stream_id": f"s-{chat}", "status": "done",
                         "answer": "离线模拟查读与交付。", "citations": cited},
            })

        client = httpx.Client
        # 批量模拟保留原子替换，省去逐题物理刷盘等待。常规中断和恢复测试仍走真实刷盘。
        with patch.object(httpx, "Client", side_effect=lambda **kw: client(transport=httpx.MockTransport(handle), **kw)), \
                patch("scripts.bank_run.os.fsync"):
            bank_run.run("http://127.0.0.1:1", target, suite=suite, published_id=version)
        self.assertEqual(submitted, list(suite.questions.values()))
        self.assertEqual(len(sessions), len(submitted))
        with patch.object(bank_judge, "Sol") as judge:
            packs, answers = bank_judge.freeze(suite, target, persist=True)
            bank_judge.freeze(SUITE, target)
            judge.assert_not_called()
        self.assertEqual(packs.keys(), answers.keys())
        self.assertTrue(all(row["状态"] == "已回答" for row in answers.values()))
        report = bank_pack_report.batch(SUITE, target)
        self.assertEqual([q["id"] for q in report["questions"]], list(suite.questions))
        self.assertTrue(all(q["attempts"][0]["status"] == "review" and "score" not in q["attempts"][0]
                            for q in report["questions"]))
        for q in report["questions"]:
            case = q["id"]
            metrics = q["attempts"][0]["metrics"]
            self.assertEqual(set(metrics), {"search", "read", "cite"})
            card = suite.scores[case]
            for stage, m in metrics.items():
                if card.get("待复核原因"):
                    self.assertEqual((m["status"], m["required"], m["matched"], m["reason"]),
                                     ("unavailable", None, None, card["待复核原因"]), case)
                else:
                    expected = (1 if stage == "cite" else 2) if case == "BF-012" else 0
                    self.assertEqual((m["status"], m["matched"], m["required"]),
                                     ("measured", expected, len(card["必要证据组"])), case)
        for page in write_report(report, target / "离线模拟"):
            html = page.read_text(encoding="utf-8")
            self.assertEqual(html.count('<article class="case"'), len(submitted))
            self.assertIn("原始参考答案", html)
            self.assertIn("本地修订答案", html)
        # 只写一份合成裁判回执，验证分组读取及未判题不被补零。
        key = next(iter(packs))
        folder = target / "独立判卷" / packs[key]["建议组别"]
        folder.mkdir()
        bank_judge.write(folder / f"{key}.json", {
            "案例编号": key, "核验": "通过", "裁判判定": {
                **packs[key]["空白输出"], **bank_judge.DIMENSIONS, "状态": "已判",
                "原始总分": 100, "原始等级": "优秀", "最终合格": True, "简要理由": "仅测试原始分数传递",
            },
        })
        checked = bank_pack_report.batch(SUITE, target)["questions"]
        self.assertEqual(checked[0]["attempts"][0]["status"], "passed")
        self.assertEqual(checked[0]["attempts"][0]["score"], 100)
        self.assertTrue(all("score" not in q["attempts"][0] for q in checked[1:]))
        self.assertEqual(bank_judge.digest(PUBLISHED / "knowledge.sqlite"), original)
        print("离线贯通", json.dumps({**bank_eval.summary(suite), "模拟独立会话": len(sessions),
                                  "核对答卷": len(answers), "版本": version}, ensure_ascii=False))
