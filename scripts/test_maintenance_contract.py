"""离线核对桌面知识库维护请求和回执契约。"""

import json
import unittest
from pathlib import Path

import yaml
from jsonschema import Draft202012Validator, ValidationError

CONTRACTS = Path(__file__).resolve().parents[1] / "contracts"


class MaintenanceContractTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.contract = yaml.safe_load((CONTRACTS / "接口定义.yaml").read_text(encoding="utf-8"))
        cls.examples = json.loads((CONTRACTS / "examples/接口契约样例.json").read_text(encoding="utf-8"))

    def validate(self, name: str, payload: object) -> None:
        Draft202012Validator({
            "components": self.contract["components"],
            "$ref": f"#/components/schemas/{name}",
        }).validate(payload)

    def test_append_accepts_multiple_files_and_keeps_sources_exclusive(self) -> None:
        attachment = {"confirmed": True, "files": ["合成甲.md", "合成乙.md"]}
        append = {**attachment, "operation": "append", "base_run_id": "r-base"}
        for payload in (
            attachment,
            {**attachment, "base_run_id": "r-base", "keep_ids": ["d0001"]},
            append,
            {**append, "files": ["合成甲.md"]},
            {**append, "files": ["同名.md", "同名.md"], "allow_same_name": True},
        ):
            with self.subTest(payload=payload):
                self.validate("Build", payload)

        for payload in (
            {**attachment, "allow_same_name": True},
            {**attachment, "operation": "append"},
            {**append, "files": []},
            {**append, "keep_ids": ["d0001"]},
            {**append, "sample_id": "synthetic"},
            {**append, "resume_run_id": "r-" + "a" * 32},
            {**append, "confirmed": False},
        ):
            with self.subTest(payload=payload), self.assertRaises(ValidationError):
                self.validate("Build", payload)

    def test_resume_keeps_dev_fields_and_rejects_append_confirmation(self) -> None:
        legacy = {"confirmed": True, "resume_run_id": "r-" + "a" * 32}
        for stage in ("extractor", "resolver"):
            resume = {**legacy, "resume_stage": stage, "preview_digest": "b" * 64, "extra_rounds": ["c" * 64]}
            with self.subTest(stage=stage):
                self.validate("Build", resume)
                for extra in ({"operation": "append"}, {"allow_same_name": False}, {"files": ["合成.md"]}):
                    with self.assertRaises(ValidationError):
                        self.validate("Build", {**resume, **extra})
        self.validate("Build", legacy)
        self.validate("Run", {**self.examples["build_accepted"]["payload"], "latest_run_id": "r-successor"})

    def test_append_receipt_and_report_keep_legacy_fields(self) -> None:
        self.validate("Run", {
            **self.examples["build_accepted"]["payload"],
            "operation": "append", "base_run_id": "r-base", "inherited_count": 1, "new_count": 2,
        })
        old_report = {"expected": 2, "covered": 2, "failures": [], "issues": [], "checks": []}
        self.validate("Report", old_report)
        append = {
            "base_run_id": "r-base", "inherited_doc_ids": ["d0001"], "new_doc_ids": ["d0002", "d0003"],
            "inherited_unchecked": [], "organizer_available_pages": ["p1"],
            "organizer_read_pages": ["p1"], "organizer_written_pages": ["p2"],
        }
        self.validate("Report", {**old_report, "append": append})
        with self.assertRaises(ValidationError):
            self.validate("Report", {**old_report, "append": {**append, "new_doc_ids": "d0002"}})

    def test_page_actions_require_matching_revision_and_action_fields(self) -> None:
        base = {"base_run_id": "r-base", "expected_revision_id": "rev-base"}
        actions = (
            {"action": "edit", "content": "# 合成示例"},
            {"action": "rename", "name": "合成新名.md"},
            {"action": "delete", "confirmed": True},
            {"action": "restore", "revision_id": "rev-old", "restore_name": "找回.md"},
        )
        for action in actions:
            with self.subTest(action=action["action"]):
                self.validate("PageChange", {**base, **action})
                with self.assertRaises(ValidationError):
                    self.validate("PageChange", {"base_run_id": "r-base", **action})
        for payload in (
            {**base, "action": "edit", "name": "不匹配.md"},
            {**base, "action": "delete", "confirmed": False},
            {**base, "action": "restore", "restore_name": "缺历史编号.md"},
        ):
            with self.subTest(payload=payload), self.assertRaises(ValidationError):
                self.validate("PageChange", payload)

    def test_candidate_switch_and_withdraw_preserve_distinct_confirmations(self) -> None:
        switch = {"current_run_id": "r-candidate"}
        self.validate("LibraryUpdate", switch)
        self.validate("LibraryUpdate", {**switch, "expected_current_run_id": "r-base", "confirm_unresolved": True})
        for field in ("expected_current_run_id", "confirm_unresolved"):
            with self.subTest(field=field), self.assertRaises(ValidationError):
                self.validate("LibraryUpdate", {field: True if field == "confirm_unresolved" else "r-base"})

        withdrawal = {"base_run_id": "r-base", "doc_id": "d0001", "confirmed": True}
        self.validate("WithdrawRequest", withdrawal)
        self.validate("WithdrawReceipt", {
            "run_id": "r-candidate", "operation": "withdraw_source", "base_run_id": "r-base", "doc_id": "d0001",
        })
        for invalid in ({"doc_id": ""}, {"confirmed": False}, {"confirm_unresolved": True}):
            with self.subTest(invalid=invalid), self.assertRaises(ValidationError):
                self.validate("WithdrawRequest", {**withdrawal, **invalid})

    def test_maintenance_routes_reference_shared_schemas(self) -> None:
        routes = self.contract["paths"]
        cases = (
            ("/runs/{run_id}/changes", "get", "200", "VersionChanges"),
            ("/runs/{run_id}/discard", "post", "200", "MaintenanceReceipt"),
            ("/libraries/{library_id}/pages", "get", "200", "PageRevision"),
            ("/libraries/{library_id}/pages/{page_id}/revisions", "get", "200", "PageRevision"),
            ("/libraries/{library_id}/pages/{page_id}/revisions/{revision_id}", "get", "200", "PageRevisionDetail"),
            ("/libraries/{library_id}/pages/{page_id}/changes", "post", "202", "MaintenanceReceipt"),
            ("/libraries/{library_id}/source-withdrawals", "post", "202", "WithdrawReceipt"),
        )
        for path, method, status, name in cases:
            with self.subTest(path=path):
                operation = routes[path][method]
                response = operation["responses"][status]["content"]["application/json"]["schema"]
                if response.get("type") == "array":
                    response = response["items"]
                self.assertEqual(response["$ref"], f"#/components/schemas/{name}")
                if method == "post":
                    header, = [p for p in operation["parameters"] if p["name"] == "Idempotency-Key"]
                    self.assertEqual((header["in"], header["required"]), ("header", True))
        for path, name in (
            ("/libraries/{library_id}/pages/{page_id}/changes", "PageChange"),
            ("/libraries/{library_id}/source-withdrawals", "WithdrawRequest"),
        ):
            body = routes[path]["post"]["requestBody"]
            self.assertTrue(body["required"])
            self.assertEqual(body["content"]["application/json"]["schema"]["$ref"], f"#/components/schemas/{name}")
