"""读取正式接口定义和共享报文，在本地验证结构与可核验的业务语义。"""

import json
import unittest
from copy import deepcopy
from pathlib import Path
from typing import Any

import yaml
from jsonschema import Draft202012Validator, FormatChecker, ValidationError

CONTRACTS_DIR = Path(__file__).resolve().parents[2] / "contracts"


class ContractTest(unittest.TestCase):
    examples: dict[str, dict[str, Any]]
    validators: dict[str, Draft202012Validator]

    @classmethod
    def setUpClass(cls) -> None:
        cls.examples = json.loads((CONTRACTS_DIR / "examples" / "接口契约样例.json").read_text(encoding="utf-8"))
        definition = yaml.safe_load((CONTRACTS_DIR / "接口定义.yaml").read_text(encoding="utf-8"))
        schemas = definition["components"]["schemas"]
        checker = FormatChecker()
        cls.validators = {}
        for name, schema in schemas.items():
            Draft202012Validator.check_schema(schema)
            # 保留接口文档中的引用路径，嵌套对象与数组也用同一份定义校验。
            cls.validators[name] = Draft202012Validator(
                {"components": {"schemas": schemas}, "$ref": f"#/components/schemas/{name}"},
                format_checker=checker,
            )

    def payload(self, name: str) -> Any:
        return deepcopy(self.examples[name]["payload"])

    def validate(self, schema: str, payload: object) -> None:
        self.validators[schema].validate(payload)

    def assert_schema_rejects(self, schema: str, payload: object) -> None:
        with self.assertRaises(ValidationError):
            self.validate(schema, payload)

    def assert_unique_citations(self, answer: dict[str, Any]) -> None:
        citation_ids = [citation["cid"] for citation in answer["citations"]]
        self.assertEqual(len(citation_ids), len(set(citation_ids)), "同侧引用编号必须唯一")

    def assert_turn_semantics(self, turn: dict[str, Any]) -> None:
        wiki = turn["wiki"]  # 知识库回答
        raw = turn["raw"]  # 原文对照
        self.assert_unique_citations(wiki)
        if raw is not None:
            self.assertNotEqual(wiki["stream_id"], raw["stream_id"], "两侧必须使用各自的执行流")
            self.assert_unique_citations(raw)

    def assert_event_belongs_to_side(self, event: dict[str, Any], turn: dict[str, Any]) -> None:
        mode = event["mode"]
        side = turn[mode]
        self.assertIsNotNone(side, "当前轮次必须已受理该侧执行")
        self.assertEqual(event["chat_id"], turn["chat_id"], "事件会话不匹配")
        self.assertEqual(event["turn_no"], turn["turn_no"], "事件轮次不匹配")
        self.assertEqual(event["stream_id"], side["stream_id"], "事件不属于当前侧的执行流")
        result = event["result"]
        if result is not None:
            self.assertEqual(result["stream_id"], event["stream_id"], "终态快照与事件的执行流不一致")
            self.assert_unique_citations(result)

    def test_every_shared_payload_matches_its_declared_schema(self) -> None:
        self.assertTrue(self.examples, "共享报文不能为空")
        for name, example in self.examples.items():
            with self.subTest(样例=name):
                schema = example["schema"]
                payload = example["payload"]
                self.validate(schema, payload)
                if schema == "Turn":
                    self.assert_turn_semantics(payload)
                elif schema == "Turns":
                    for turn in payload:
                        self.assert_turn_semantics(turn)

    def test_build_requires_authorization_and_exclusive_source_selection(self) -> None:
        sample = self.payload("build_from_sample")
        previous = self.payload("build_from_version")
        # 表单样例校验逻辑值，真实文件的编码与内容留给上传联调。
        upload = {"confirmed": True, "files": ["合成修订公告.md"]}
        previous_and_upload = {**previous, "keep_ids": [], "files": upload["files"]}
        for payload in (sample, previous, upload, previous_and_upload):
            with self.subTest(来源=payload):
                self.validate("Build", payload)

        unauthorized = {key: value for key, value in sample.items() if key != "confirmed"}
        for reason, payload in (
            ("未授权", unauthorized),
            ("拒绝授权", {**sample, "confirmed": False}),
            ("授权必须为布尔值", {**sample, "confirmed": "true"}),
            ("混用案例和旧版", {**sample, **previous}),
            ("混用案例和上传", {**sample, **upload}),
            ("上传夹带保留编号", {**upload, "keep_ids": ["d1"]}),
            ("旧版缺保留清单", {"confirmed": True, "base_run_id": "r1"}),
            ("空保留清单且无新文件", {**previous, "keep_ids": []}),
            ("保留编号重复", {**previous, "keep_ids": ["d1", "d1"]}),
            ("没有任何来源", {"confirmed": True}),
            ("提交未定义的模型字段", {**sample, "model": "unapproved"}),
        ):
            with self.subTest(反例=reason):
                self.assert_schema_rejects("Build", payload)

    def test_build_extra_rounds_require_explicit_resume_and_complete_preview(self) -> None:
        selection = {
            "confirmed": True, "resume_run_id": "r-" + "a" * 32, "resume_stage": "extractor",
            "preview_digest": "b" * 64, "extra_rounds": ["c" * 64, "d" * 64],
        }
        self.validate("Build", selection)
        for field in ("resume_run_id", "resume_stage", "preview_digest"):
            with self.subTest(missing=field):
                self.assert_schema_rejects("Build", {key: value for key, value in selection.items() if key != field})
        for rounds in ([], [""], ["c" * 64, "c" * 64], ["x" * 64]):
            with self.subTest(rounds=rounds):
                self.assert_schema_rejects("Build", {**selection, "extra_rounds": rounds})

    def test_chat_post_instance_and_comparison_retry_headers(self) -> None:
        definition = yaml.safe_load((CONTRACTS_DIR / "接口定义.yaml").read_text(encoding="utf-8"))
        instance = definition["components"]["parameters"]["WikiInstance"]
        self.assertEqual((instance["name"], instance["in"], instance["required"]), ("X-Wiki-Instance", "header", True))
        for path in ("/chats", "/chats/{chat_id}/turns", "/chats/{chat_id}/turns/{turn_no}/compare",
                     "/chats/{chat_id}/turns/{turn_no}/stop"):
            with self.subTest(path=path):
                operation = definition["paths"][path]["post"]
                self.assertIn({"$ref": "#/components/parameters/WikiInstance"}, operation["parameters"])
                self.assertIn("STATE_CHANGED", operation["responses"]["409"]["description"])
        comparison = definition["paths"]["/chats/{chat_id}/turns/{turn_no}/compare"]["post"]
        retry_header, = [item for item in comparison["parameters"] if item.get("name") == "X-Wiki-Retry-Stream"]
        self.assertEqual((retry_header["in"], retry_header["required"]), ("header", False))

    def test_build_budget_requires_a_complete_cost_snapshot_and_accepts_old_records(self) -> None:
        from backend.wiki.domain.build_usage import BuildUsage

        legacy = self.payload("build_usage_complete")
        self.assertIsNone(BuildUsage.model_validate(legacy).cost_used_micro_cny)
        current = self.payload("build_usage_funds")
        self.assertIsNone(BuildUsage.model_validate(current).token_limit)
        self.validate("BuildUsage", current)
        for patch in ({"cost_reserved_micro_cny": None}, {"cost_limit_micro_cny": 0},
                      {"cost_used_micro_cny": -1}, {"cost_reserved_micro_cny": 0.1},
                      {"request_limit": 0}, {"token_limit": 0}):
            invalid = {**current, **patch}
            with self.subTest(patch=patch):
                self.assert_schema_rejects("BuildUsage", invalid)
                with self.assertRaises(ValueError):
                    BuildUsage.model_validate(invalid)

    def test_build_cancel_and_publish_have_incompatible_terminal_states(self) -> None:
        cancelled = self.payload("build_cancelled")
        accepted = self.payload("build_accepted")
        published = {
            **cancelled,
            "status": self.payload("build_published_event")["status"],
            "cancel_requested": False,
        }
        self.validate("Run", published)
        for reason, payload in (
            ("已取消但无受理标记", {**cancelled, "cancel_requested": False}),
            ("已发布但取消已受理", {**published, "cancel_requested": True}),
            ("终态仍有当前阶段", {**cancelled, "phase": "整理"}),
            ("终态缺少结束时间", {**cancelled, "finished_at": None}),
            ("排队已有结束时间", {**accepted, "finished_at": cancelled["finished_at"]}),
            ("开始时间缺时区", {**accepted, "created_at": "2026-12-14T09:00:00"}),
        ):
            with self.subTest(反例=reason):
                self.assert_schema_rejects("Run", payload)

    def test_wiki_and_comparison_have_independent_event_results(self) -> None:
        turn = self.payload("comparison_done")
        wiki_events = [
            self.payload(name)
            for name in ("answer_first_delta", "answer_next_delta", "answer_done")
        ]
        raw_done = self.payload("comparison_done_event")
        for event in (*wiki_events, raw_done):
            with self.subTest(模式=event["mode"], 序号=event["seq"]):
                self.assert_event_belongs_to_side(event, turn)

        # 两条流各自从一开始，终态快照与对应侧一致。
        self.assertEqual([event["seq"] for event in wiki_events], list(range(1, len(wiki_events) + 1)))
        self.assertEqual(raw_done["seq"], 1)
        self.assertEqual(wiki_events[-1]["result"], turn["wiki"])
        self.assertEqual(raw_done["result"], turn["raw"])

        for reason, event in (
            ("事件会话不匹配", {**raw_done, "chat_id": "other-chat"}),
            ("事件轮次不匹配", {**raw_done, "turn_no": raw_done["turn_no"] + 1}),
            ("事件不属于当前侧的执行流", {**raw_done, "stream_id": turn["wiki"]["stream_id"]}),
            (
                "终态快照与事件的执行流不一致",
                {**raw_done, "result": {**raw_done["result"], "stream_id": "old"}},
            ),
        ):
            with self.subTest(反例=reason):
                self.validate("AnswerEvent", event)
                with self.assertRaisesRegex(AssertionError, reason):
                    self.assert_event_belongs_to_side(event, turn)

        # 对照只有在已受理时才能接收该侧事件，同时两侧模式不能互换。
        with self.assertRaisesRegex(AssertionError, "当前轮次必须已受理该侧执行"):
            self.assert_event_belongs_to_side(raw_done, self.payload("turn_supported"))
        self.assert_schema_rejects("Turn", {**turn, "raw": {**turn["raw"], "mode": "wiki"}})

        # 两侧各自结构正确，仍不能使用相同流编号。
        turn["raw"]["stream_id"] = turn["wiki"]["stream_id"]
        self.validate("Turn", turn)
        with self.assertRaisesRegex(AssertionError, "两侧必须使用各自的执行流"):
            self.assert_turn_semantics(turn)

    def test_answer_events_reject_inconsistent_delta_stop_and_failure(self) -> None:
        delta = self.payload("answer_first_delta")
        stopped = self.payload("answer_stopped")
        failed = self.payload("answer_failed")
        done = self.payload("answer_done")
        for event, turn_name in ((stopped, "turn_stopped"), (failed, "turn_failed")):
            with self.subTest(终态=event["kind"]):
                turn = self.payload(turn_name)
                self.assert_event_belongs_to_side(event, turn)
                self.assertEqual(event["result"], turn["wiki"])

        for reason, payload in (
            ("增量正文为空", {**delta, "delta": ""}),
            ("增量携带终态", {**delta, "result": done["result"]}),
            ("停止携带正文", {**stopped, "delta": "临时正文"}),
            ("停止携带完成快照", {**stopped, "result": done["result"]}),
            ("失败缺错误详情", {**failed, "result": {**failed["result"], "error": None}}),
            ("终态模式不一致", {**done, "mode": "raw"}),
        ):
            with self.subTest(反例=reason):
                self.assert_schema_rejects("AnswerEvent", payload)

    def test_missing_partial_and_conflicting_evidence_constraints(self) -> None:
        missing = self.payload("turn_missing")
        partial = self.payload("turn_partial")
        conflict = self.payload("turn_conflict")
        citations = conflict["wiki"]["citations"]
        for reason, turn in (
            ("缺证却给出引用", {**missing, "wiki": {**missing["wiki"], "citations": citations[:1]}}),
            ("部分有据却漏掉缺口", {**partial, "gap": None}),
            ("缺口仅含空白", {**partial, "gap": " \t"}),
            ("失败却生成缺口", {**self.payload("turn_failed"), "gap": partial["gap"]}),
            ("表示冲突却没有任何出处", {**conflict, "wiki": {**conflict["wiki"], "citations": []}}),
        ):
            with self.subTest(反例=reason):
                self.assert_schema_rejects("Turn", turn)

        # 一个可查引文中也可能并列相异的陈述，不能以不同编号数代替语义核对。
        self.validate("Turn", {**conflict, "wiki": {**conflict["wiki"], "citations": citations[:1]}})
        # 不同摘录使用相同编号时，结构的数组去重仍会通过。
        citations[1]["cid"] = citations[0]["cid"]
        self.validate("Turn", conflict)
        with self.assertRaisesRegex(AssertionError, "同侧引用编号必须唯一"):
            self.assert_turn_semantics(conflict)
