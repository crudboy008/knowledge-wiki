"""隔离临时库与合成模型回执，验证撤回的受理、重写、候选及历史。"""
import json
from dataclasses import replace
import tempfile
from typing import Any
import unittest
from collections.abc import AsyncIterator
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from backend.tests.test_append_build import AppendHTTPFixture
from backend.tests.test_public_build import _Model
from backend.tests.test_withdrawal_prep import _fixture, _snapshot
from backend.wiki.application.withdrawal_plan import discover, plan_withdrawal
from backend.wiki.main import create_app
from backend.wiki.private_web import PrivateWebRoot
from backend.wiki.runtime.protocol import ModelRequest, ModelReply, ToolCall, Usage


class _AppendFixture(_Model):
    def __init__(self) -> None:
        super().__init__()
        self.plans: list[tuple[str, ...]] = []
        self.entity_path = "wiki/entities/star.md"

    async def receive(self, request: ModelRequest) -> AsyncIterator[ModelReply]:
        task = json.loads(str(request.messages[1]["content"]))
        if request.role == "builder":
            self.plans.append(tuple(batch["batch_id"] for batch in task["batches"]))
        if "维护范围" not in task:
            async for reply in super().receive(request):
                yield reply
            return
        outputs = [json.loads(str(message["content"])) for message in request.messages if message["role"] == "tool"]
        index = len(outputs)
        page = self.entity_path
        commands: list[tuple[str, dict[str, Any]]]
        if request.role in ("extractor", "analyzer"):
            directory = task["原文目录"]
            doc, = task["维护范围"]["本轮新增原件"]
            source = directory + doc + ".txt"
            commands = [("read", {"file_path": "wiki/_schema.md"}), ("read", {"file_path": source}),
                        ("read", {"file_path": page})]
            if request.role == "extractor":
                commands.extend([
                    ("read", {"file_path": "batches/b0001/d0001.txt"}),
                    ("edit", {"file_path": page, "old_string": self.fact,
                              "new_string": self.fact + f"\n- 新件补充另一个办理窗口 [{doc}-c0001]"}),
                    ("read", {"file_path": page}),
                    ("finish", {"result": {"documents_filed": [doc + ".txt"]}}),
                ])
            else:
                commands.append(("finish", {"result": {}}))
        else:
            commands = [("glob", {"path": "wiki", "pattern": "**/*.md"}),
                        ("read", {"file_path": "wiki/_index.md"}),
                        ("finish", {"result": {"index_entries": 3, "changes": "核对原有知识目录。"}})]
        if index >= len(commands):
            yield ModelReply(content="已发送全部合成回执。")
            return
        name, arguments = commands[index]
        self.calls += 1
        yield ModelReply(calls=(ToolCall(f"append-{self.calls}", name, json.dumps(arguments, ensure_ascii=False)),),
                         usage=Usage(120, 28, None))


class _WithdrawalFixture(_AppendFixture):
    def __init__(self) -> None:
        super().__init__()
        self.requests: list[str] = []
        self.withdraw_roles: set[str] = set()

    async def receive(self, request: ModelRequest) -> AsyncIterator[ModelReply]:
        task = json.loads(str(request.messages[1]["content"]))
        if "撤回重写页" in task:
            self.requests.append(json.dumps(request.messages, ensure_ascii=False))
            self.withdraw_roles.add(request.role)
            if request.role in ("extractor", "analyzer"):
                async for reply in _Model.receive(self, request):
                    yield reply
                return
        async for reply in super().receive(request):
            yield reply


class WithdrawalTests(unittest.TestCase):
    def test_existing_keys_and_citations_ignore_title_filename_and_navigation(self) -> None:
        base, _ = _fixture(shared=True)
        pages = {page.info.id: page for page in base.pages}
        # 名字和展示标题可以变化，已有引证决定共同贡献，普通入链不能算。
        page = pages["kept"]
        pages["kept"] = replace(page, info=replace(page.info, title="共享页", file_name="other-name"))
        base = replace(base, pages=tuple(pages.values()))
        plan = plan_withdrawal(base, "d0001")
        self.assertEqual(plan.affected_doc_ids, ("d0002", "d0003"))
        self.assertEqual(plan.retired_page_ids, ("sole",))
        self.assertEqual(plan.rebuild_page_ids, ("shared",))
        self.assertEqual(plan.unresolved, ())
        self.assertEqual(discover(base, plan, base.pages), plan)
        pages["kept"] = _snapshot(pages["kept"].info, "- 新发现共同依据 [d0002-c0001] [d0004-c0001]")
        more = discover(base, plan, pages.values())
        self.assertEqual(more.late_doc_ids, ("d0004",))
        self.assertEqual(discover(base, more, pages.values()), more)


    def test_withdraw_shared_page_rebuild_then_switch(self) -> None:
        model = _WithdrawalFixture()
        builds = AppendHTTPFixture()
        library = "/api/v1/libraries/default"
        url = library + "/source-withdrawals"
        with (
            tempfile.TemporaryDirectory() as directory,
            patch("backend.wiki.main.application_connection", return_value=None),
            patch("backend.wiki.main.ApplicationModel", return_value=model),
        ):
            root = Path(directory)
            with TestClient(create_app(private_web=PrivateWebRoot(root.resolve())), base_url="http://127.0.0.1") as client:
                first, _ = builds.done(client, builds.post(client, "initial", "合成材料.txt"))
                base, prior = builds.done(client, builds.post(client, "append", "合成材料.txt", base=first, same=True))
                self.assertEqual(prior["run"]["status"], "ready", prior["report"])
                switch = client.patch(library, json={"current_run_id": base, "expected_current_run_id": first})
                self.assertEqual(switch.status_code, 200, switch.text)
                data = {"base_run_id": base, "doc_id": "d0002", "confirmed": True}
                headers = {"Idempotency-Key": "withdraw"}
                bad = client.post(url, json={**data, "files": []}, headers=headers)
                self.assertEqual(bad.status_code, 422)
                accepted = client.post(url, json=data, headers=headers)
                candidate, result = builds.done(client, accepted)
                self.assertEqual(result["run"]["status"], "ready", (result["report"], result["events"][-3:]))
                self.assertEqual(result["run"]["affected_doc_ids"], ["d0001"])
                self.assertEqual(result["run"]["rebuild_page_ids"], ["star"])
                self.assertEqual([doc["doc_id"] for doc in result["documents"]], ["d0001"])
                self.assertEqual(model.plans[-1], ("b0001",))
                self.assertTrue({"extractor", "analyzer", "organizer"} <= model.withdraw_roles)
                self.assertNotIn("新件补充另一个办理窗口", "".join(model.requests))
                self.assertNotIn("d0002-c0001", "".join(model.requests))
                self.assertEqual(client.get("/api/v1/libraries").json()[0]["current_run_id"], base)
                again = client.post(url, json=data, headers=headers)
                self.assertEqual(again.json(), accepted.json())
                switch = client.patch(library, json={"current_run_id": candidate, "expected_current_run_id": base})
                self.assertEqual(switch.status_code, 200, switch.text)
                last = client.post(url, json={**data, "base_run_id": candidate, "doc_id": "d0001"},
                                   headers={"Idempotency-Key": "last"})
                self.assertEqual(last.status_code, 409, last.text)
                self.assertIn("最后一份", last.text)
            with TestClient(create_app(private_web=PrivateWebRoot(root.resolve())), base_url="http://127.0.0.1") as client:
                self.assertEqual(client.get("/api/v1/libraries").json()[0]["current_run_id"], candidate)
                for version, doc, status in ((base, "d0002", 200), (candidate, "d0002", 404), (candidate, "d0001", 200)):
                    response = client.get(f"/api/v1/runs/{version}/citations/{doc}-c0001")
                    self.assertEqual(response.status_code, status, response.text)
