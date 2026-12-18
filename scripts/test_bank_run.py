"""银行制度评测客户端离线测试。模型和服务响应均为合成数据。"""

import json
import tempfile
import unittest
from collections import Counter
from pathlib import Path
from typing import Any
from unittest.mock import patch

import httpx

from backend.wiki.domain.materials import SourceInput, doc_summary
from backend.wiki.domain.preparation import prepare_batches, prepare_document
from backend.wiki.infrastructure.material_files import write_preparation, write_snapshots
from scripts import bank_run
from scripts.bank_pack import EvaluationPack


_DOCUMENT = bank_run._InputDocument("A01", "A01_离线验证.md", "# 测试\n\n支持第一条。支持第二条。\n".encode())
_QUESTIONS = [
    bank_run._Question("BF-001", "怎样处理第一种情况？"),
    bank_run._Question("BF-002", "怎样处理第二种情况？"),
]


class _OfflineService:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.actions: Counter[tuple[str, str]] = Counter()
        self.build: dict[str, Any] | None = None
        self.chats: dict[str, dict[str, Any]] = {}
        self.answers_sent: list[str] = []
        self.stop_after_answer = False
        self.lose_answer_receipt = False
        self.lose_build_receipt = False
        self.fail_build = False
        self.additional_source = False
        self.reject_answer = False
        self.inputs = [SourceInput(_DOCUMENT.name, _DOCUMENT.content)]
        self.questions = _QUESTIONS

    def handle(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path.removeprefix("/api/v1")
        method = request.method
        self.actions[method, path] += 1
        if method == "POST":
            self._check("idempotency-key" in request.headers)
            self._check(not (self.root / "停止.json").exists())
        if path == "/runs":
            return self._build(request)
        if path == "/runs/r-offline":
            rows = [doc_summary(f"d{number:04}", source) for number, source in enumerate(self.inputs, 1)]
            if self.additional_source:
                rows.append(doc_summary("d0002", SourceInput("未知资料.md", b"unknown")))
            return httpx.Response(200, json={"run": self.build, "documents": rows, "usage": None})
        if path == "/chats" and method == "POST":
            self._check(json.loads(request.content) == {"run_id": "r-offline"})
            number = self.actions[method, path]
            return httpx.Response(201, json={"chat_id": f"c{number}", "run_id": "r-offline"})
        if path.startswith("/chats/"):
            return self._chat(request, path)
        raise AssertionError("客户端发出了超出银行评测的服务动作。")

    def _build(self, request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, json=[self.build] if self.build else [])
        journal = bank_run._read(self.root / "构建提交.json")
        self._check(journal.get("记录状态") == "提交前已留痕")
        self._check(not (self.root / "当前题.txt").exists())
        self._check(request.content.count(b'name="files"') == len(self.inputs))
        self._check(b'name="confirmed"\r\n\r\ntrue' in request.content)
        for source in self.inputs:
            self._check(source.display_name.encode() in request.content and source.zh_bytes in request.content)
        self._check("仅裁判可见的评分参考".encode() not in request.content)
        self._check(not any(key in request.content for key in (b'name="sample_id"', b'name="base_run_id"')))
        self.install_release(journal["版本名"])
        if self.lose_build_receipt:
            raise httpx.ReadError("模拟构建回执断开", request=request)
        assert self.build is not None
        return httpx.Response(202, json={**self.build, "status": "queued"})

    def install_release(self, name: str = "离线已有版本") -> None:
        self.build = {
            "run_id": "r-offline", "version_name": name,
            "status": "failed" if self.fail_build else "ready",
            "created_at": "2026-12-16T00:00:00+00:00", "finished_at": "2026-12-16T00:00:07+00:00",
        }
        target = self.root / "data" / "runs" / "r-offline"
        target.mkdir(parents=True)
        documents = tuple(prepare_document(f"d{number:04}", source, batch_chars=8)
                          for number, source in enumerate(self.inputs, 1))
        prepared = prepare_batches("r-offline", documents)
        write_snapshots(target, prepared)
        write_preparation(target, prepared)

    def _chat(self, request: httpx.Request, path: str) -> httpx.Response:
        _, _, chat_id, route, *rest = path.split("/")
        self._check(route == "turns" and rest in ([], ["1"]))
        if request.method == "GET":
            turn = self.chats.get(chat_id)
            if not rest:
                return httpx.Response(200, json=[turn] if turn else [])
            return httpx.Response(200, json=turn)

        case_number = len(self.answers_sent)
        question = self.questions[case_number]
        self._check(json.loads(request.content) == {"question": question.text})
        self._check((self.root / "当前题.txt").read_text(encoding="utf-8") == f"{question.case_id}\n")
        journal = bank_run._read(self.root / "逐题" / f"{question.case_id}.json")
        self._check(journal.get("状态") == "已留痕待核对")
        self._check(journal.get("会话编号") == chat_id)
        self._check(chat_id not in self.chats and not rest)
        self.answers_sent.append(question.text)
        if self.reject_answer:
            return httpx.Response(422, json={
                "code": "INVALID_INPUT", "message": "合成拒绝", "request_id": "offline",
                "retryable": False, "items": [],
            })
        running = {"mode": "wiki", "stream_id": f"s{chat_id}", "status": "running", "citations": []}
        done = {
            **running, "status": "done", "answer": "仅为离线答案。", "elapsed_ms": 27, "tokens": 123,
            "citations": [{"cid": "d0001-c0003", "doc_id": "d0001", "zh": {"start": 4, "end": 4, "excerpt": "支持第二条。"}}],
        }
        turn = {"chat_id": chat_id, "turn_no": 1, "question": question.text, "wiki": done, "raw": None}
        self.chats[chat_id] = turn
        if self.stop_after_answer:
            (self.root / "停止.json").write_text("{}", encoding="utf-8")
        if self.lose_answer_receipt:
            raise httpx.ReadError("模拟问答回执断开", request=request)
        return httpx.Response(202, json={**turn, "wiki": running})

    @staticmethod
    def _check(condition: bool) -> None:
        if not condition:
            raise AssertionError("离线模拟收到不符合约定的提交。")


class BankRunTest(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.service = _OfflineService(self.root)
        transport = httpx.MockTransport(self.service.handle)
        factory = httpx.Client

        def client(**kwargs: Any) -> httpx.Client:
            return factory(transport=transport, **kwargs)

        self.enterContext(patch.object(httpx, "Client", client))
        self.enterContext(patch.object(bank_run, "sleep"))

    def _suite(self, fingerprint: str = "a" * 64) -> EvaluationPack:
        return EvaluationPack(
            root=self.root / "模拟评测包",
            documents={source.display_name: source.zh_bytes for source in self.service.inputs},
            questions={question.case_id: question.text for question in self.service.questions},
            scores={question.case_id: {"参考答案": "仅裁判可见的评分参考", "必要证据组": [],
                                       "待复核原因": "模拟运行，不评价制度内容"} for question in self.service.questions},
            fingerprint=fingerprint,
            manual="仅裁判可见的评分参考",
        )

    def _run(self, *, resume: bool = False, published_id: str | None = None) -> None:
        bank_run.run("http://127.0.0.1:8211", self.root, resume=resume, suite=self._suite(), published_id=published_id)

    def _results(self) -> list[dict[str, Any]]:
        return [bank_run._object(json.loads(line)) for line in
                (self.root / "问答结果.jsonl").read_text(encoding="utf-8").splitlines()]

    def test_same_release_unique_sessions_and_original_line_map(self) -> None:
        self._run()
        initial_build = bank_run._read(self.root / "构建提交.json")
        self._run(resume=True)
        continued_build = bank_run._read(self.root / "构建提交.json")
        self.assertEqual(initial_build["应用耗时毫秒"], 7000)
        self.assertEqual(initial_build["观测耗时毫秒"], continued_build["观测耗时毫秒"])
        self.assertEqual(self.service.actions["POST", "/runs"], 1)
        self.assertEqual(self.service.actions["POST", "/chats"], 2)
        self.assertEqual(self.service.answers_sent, [item.text for item in _QUESTIONS])
        results = self._results()
        self.assertEqual([row["状态"] for row in results], ["已回答", "已回答"])
        self.assertTrue(all(row["版本编号"] == "r-offline" for row in results))
        self.assertEqual(results[0]["回答"], "仅为离线答案。")
        self.assertEqual(results[0]["引用原文定位"][0]["原文行号"], [3, 3])
        self.assertEqual(results[0]["引用原文定位"][0]["原文起列与末列"], [6, 12])
        self.assertFalse((self.root / "当前题.txt").exists())

    def test_stop_marker_allows_terminal_read_but_prevents_next_question(self) -> None:
        self.service.stop_after_answer = True
        with self.assertRaisesRegex(bank_run.EvaluationPaused, "停止.json"):
            self._run()
        self.assertEqual([row["状态"] for row in self._results()], ["已回答", "未执行"])
        self.assertEqual(self.service.actions["POST", "/chats"], 1)

    def test_lost_build_receipt_and_lost_answer_receipt_use_read_only_recovery(self) -> None:
        self.service.lose_build_receipt = True
        with self.assertRaises(bank_run.EvaluationPaused):
            self._run()
        self.assertEqual(self.service.actions["POST", "/chats"], 0)
        self.service.lose_answer_receipt = True
        with self.assertRaises(bank_run.EvaluationPaused):
            self._run(resume=True)
        self.service.lose_answer_receipt = False
        self._run(resume=True)
        self.assertEqual(self.service.actions["POST", "/runs"], 1)
        self.assertEqual(self.service.actions["POST", "/chats/c1/turns"], 1)
        self.assertEqual(self.service.actions["GET", "/chats/c1/turns"], 1)
        self.assertEqual([row["状态"] for row in self._results()], ["已回答", "已回答"])

    def test_lost_turn_stays_unscored_without_reposting(self) -> None:
        self.service.lose_answer_receipt = True
        with self.assertRaises(bank_run.EvaluationPaused):
            self._run()
        del self.service.chats["c1"]
        self.service.lose_answer_receipt = False
        self._run(resume=True)
        self.assertEqual(self.service.actions["POST", "/chats/c1/turns"], 1)
        self.assertEqual([row["状态"] for row in self._results()], ["记录丢失", "已回答"])

    def test_confirmed_rejection_is_counted_and_not_reposted(self) -> None:
        self.service.reject_answer = True
        self._run()
        self._run(resume=True)
        self.assertEqual(len(self.service.answers_sent), 2)
        self.assertEqual([row["状态"] for row in self._results()], ["系统失败", "系统失败"])

    def test_unpublished_release_never_starts_questions(self) -> None:
        self.service.fail_build = True
        with self.assertRaisesRegex(bank_run.EvaluationPaused, "未确认发布"):
            self._run()
        self.assertEqual(self.service.actions["POST", "/chats"], 0)
        self.assertEqual([row["状态"] for row in self._results()], ["未执行", "未执行"])
        self.assertEqual(bank_run._read(self.root / "执行摘要.json")["版本编号"], "r-offline")

    def test_mismatched_release_never_starts_questions(self) -> None:
        self.service.additional_source = True
        with self.assertRaisesRegex(bank_run.EvaluationPaused, "资料集合与本轮评测正文不一致"):
            self._run()
        self.assertEqual(self.service.actions["POST", "/chats"], 0)

    def test_nonfixed_pack_and_blind_requests(self) -> None:
        self.service.inputs.append(SourceInput("X201_补充文件.md", "制度编号 X201 | 版本 V1\n\n适用条件。\n".encode()))
        self.service.questions = [bank_run._Question("CHECK-1031", "应核对哪些条件？")]
        self._run()
        self.assertEqual([row["案例编号"] for row in self._results()], ["CHECK-1031"])
        sources = bank_run._read(self.root / "来源映射.json")["资料"]
        self.assertEqual(list(sources), ["d0001", "d0002"])
        self.assertEqual(sources["d0002"]["版本"], "V1")
        self.assertNotIn("仅裁判可见的评分参考", (self.root / "问答结果.jsonl").read_text(encoding="utf-8"))

    def test_no_pack_rejected_before_contacting_service(self) -> None:
        with self.assertRaisesRegex(ValueError, "必须显式指定评测包"):
            bank_run.run("http://127.0.0.1:8211", self.root)
        self.assertFalse(self.service.actions)
        self.assertFalse((self.root / "评测包锁定.json").exists())

    def test_resume_rejects_changed_fingerprint_or_release_before_service_contact(self) -> None:
        self._run()
        actions = self.service.actions.copy()
        with self.assertRaisesRegex(bank_run.EvaluationPaused, "续接记录不一致"):
            bank_run.run("http://127.0.0.1:8211", self.root, resume=True, suite=self._suite("b" * 64))
        with self.assertRaisesRegex(bank_run.EvaluationPaused, "续接记录不一致"):
            self._run(resume=True, published_id="r-different")
        self.assertEqual(self.service.actions, actions)
        self.assertEqual(bank_run._read(self.root / "评测包锁定.json")["评测包指纹"], "a" * 64)

    def test_existing_release_reused_on_first_run_and_resume(self) -> None:
        self.service.install_release()
        source = self.root / "data" / "runs" / "r-offline" / "sources.json"
        before = source.read_bytes()
        self._run(published_id="r-offline")
        self._run(resume=True, published_id="r-offline")
        self.assertEqual(self.service.actions["POST", "/runs"], 0)
        self.assertEqual(self.service.actions["GET", "/runs/r-offline"], 2)
        self.assertEqual(self.service.actions["POST", "/chats"], 2)
        self.assertEqual(source.read_bytes(), before)
        build_record = bank_run._read(self.root / "构建提交.json")
        self.assertIsNone(build_record["观测耗时毫秒"])
        self.assertEqual(build_record["应用耗时毫秒"], 7000)
        self.assertEqual(bank_run._read(self.root / "构建状态.json")["status"], "ready")
        self.assertEqual(bank_run._read(self.root / "来源映射.json")["版本编号"], "r-offline")

    def test_existing_release_mismatch_blocks_questions(self) -> None:
        self.service.install_release()
        self.service.additional_source = True
        with self.assertRaisesRegex(bank_run.EvaluationPaused, "资料集合与本轮评测正文不一致"):
            self._run(published_id="r-offline")
        self.assertFalse(any(method == "POST" for method, _ in self.service.actions))

    def test_existing_stop_marker_prevents_all_submissions(self) -> None:
        (self.root / "停止.json").write_text("{}", encoding="utf-8")
        with self.assertRaisesRegex(bank_run.EvaluationPaused, "停止.json"):
            self._run()
        self.assertFalse(any(method == "POST" for method, _ in self.service.actions))


if __name__ == "__main__":
    unittest.main()
