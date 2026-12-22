"""产品双入口与迁移前装配对照。临时目录和进程内模型，独立评测不参与运行。"""

import json
import os
from asyncio import Event
from collections.abc import AsyncIterator
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from fastapi.testclient import TestClient

from backend.tests.test_one_entry import create_fixture_app
from backend.tests.test_inquiry_runtime import _frames
from backend.tests.test_public_build import _Model
from backend.wiki.application.chat_service import ChatService
from backend.wiki.application.inquiry_port import InquiryRequest
from backend.wiki.application.reader import Evidence
from backend.wiki.domain.preparation import prepare_batches
from backend.wiki.main import create_app
from backend.wiki.model_route import BANK_EVAL
from backend.wiki.private_web import PrivateWebRoot
from backend.wiki.runtime.inquiry import InquiryEngine
from backend.wiki.runtime.knowledge import KnowledgeWorker
from backend.wiki.runtime.protocol import ModelReply, ModelRequest, TextDelta

QUESTION = "资料室中 Squarespace 的登记期限是多少？"
NOTICE = "星桥已实施登记，登记期限为三年。"

# 迁移前实测的静态正文、工具定义及固定任务或挂载说明。迁移时逐角色核对差异。
ORDINARY = {
    "规范": "9e5fb105cac11499184d17cb", "builder": "edaab94b37cef3e870a0c0e1",
    "extractor": "5bf334fd3b8ef634f8bea06e", "resolver": "5e6e58b329f8d97736cf49fc",
    "analyzer": "b88ec3702e21c54abdc0018b", "organizer": "43e1ce56418500732541a0c6",
    "analyst": "bd805180691ab7a77844c851", "baseline": "212e19dacba8e0d5ede15b80",
}
PRIVATE = {
    "规范": "d56ad1d2fa5c19488fb13273", "builder": "3885f94c65798ccfb480d99b",
    "extractor": "e7159a5c6cadbf752737061b", "resolver": "542037587942dd9cda11cb26",
    "analyzer": "1bde715252f454d2cfb71c26", "organizer": "f6da0370991819dc0aa3de77",
    "analyst": "bd805180691ab7a77844c851", "baseline": "8a10ebfa0384a2267b84757a",
}

# 建库 24 统一装配基线，仅供对照建库 25 已批准的角色差异。
MIGRATED = {
    **PRIVATE, "规范": "e1a1a9b6dc575fc323c2792a", "builder": "c21b084bb90798912393b53a",
    "extractor": "b576ad1f6ca103adcaf908b9", "resolver": "01f5bae13f244f10693e8149",
}


# 从建库 25 的工具定义独立核对。保留工具顺序、完整参数结构和未获准变更的说明。
BUILD_25_TOOLS = {
    "builder": "cf1cbb66a638b4860a516671",
    "extractor": "8c8b1c2acc5a4eab9c05075d",
    "resolver": "9fd651c79e43a3afe61e3119",
    "analyzer": "971001fcacb8c62af72898c1",
    "organizer": "6a173841298a3966438b7a51",
    "analyst": "78eeb7dd2933eead3f0ba2d0",
    "baseline": "ea5e97e4cc32b63c2a89f28d",
}
BUILD_25_GREP_HELP = "按内容查找匹配行。命中是定位，引用前仍须读原书证。"
PRODUCT_GREP_HELP = "按内容查找匹配行。命中只用于定位，引用前仍须读取对应原文或知识页。"


class Capture:
    ready = True

    def __init__(self) -> None:
        self.first: dict[str, ModelRequest] = {}  # 各角色第一次收到的实际请求。
        self.script = _Model("review")  # 模拟文件工具往返，保留原文引用。

    async def receive(self, request: ModelRequest) -> AsyncIterator[ModelReply | TextDelta]:
        self.first.setdefault(request.role, request)
        if request.role in ("analyst", "baseline"):
            for frame in _frames("资料未提供。"):
                yield frame
            return
        async for reply in self.script.receive(request):
            yield reply


async def ask(engine: InquiryEngine, run_id: str) -> None:
    async def emit(_: str) -> None:
        pass

    await engine.answer(InquiryRequest(run_id, "wiki", QUESTION), emit, Event())
    await engine.answer(InquiryRequest(run_id, "raw", QUESTION), emit, Event())


def fingerprint(*parts: object) -> str:
    raw = json.dumps(parts, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return sha256(raw.encode()).hexdigest()[:24]


class PromptBaselineTests(TestCase):
    def check_evidence(self, evidence: Evidence) -> None:
        self.assertEqual((evidence["cid"], evidence["doc_id"]), ("d0001-c0001", "d0001"))
        locator = evidence["zh"]
        assert isinstance(locator, dict)
        self.assertEqual((locator["start"], locator["end"]), (1, 1))
        self.assertEqual(evidence["zh"]["excerpt"], NOTICE)

    def check_question(self, role: str, task: dict[str, object]) -> None:
        self.assertEqual(task["本轮用户问题" if role == "analyst" else "完整问题"], QUESTION)

    def check_tools(self, role: str, request: ModelRequest) -> None:
        baseline_tools = []
        for tool in request.tools:
            function = tool["function"]
            assert isinstance(function, dict)
            if function["name"] == "grep":
                description = function["description"]
                assert isinstance(description, str)
                self.assertTrue(description.startswith(PRODUCT_GREP_HELP), description)
                # 仅还原已批准改写的说明前缀，角色专属后缀和参数内文字一同参与对照。
                restored = BUILD_25_GREP_HELP + description.removeprefix(PRODUCT_GREP_HELP)
                tool = {**tool, "function": {**function, "description": restored}}
            baseline_tools.append(tool)
        self.assertEqual(fingerprint(baseline_tools), BUILD_25_TOOLS[role])

    def test_wrong_excerpt_and_misplaced_question_fail_comparison(self) -> None:
        with self.assertRaises(AssertionError):
            self.check_evidence({"cid": "d0001-c0001", "doc_id": "d0001", "original": None, "as_of": None, "basis": None,
                                 "zh": {"start": 1, "end": 1, "excerpt": "错误的合成原文。"}})
        for role in ("analyst", "baseline"):
            with self.subTest(role=role), self.assertRaises(AssertionError):
                self.check_question(role, {"本轮用户问题": "", "完整问题": "", "其他字段": QUESTION})

    def capture(self, private: bool) -> dict[str, str]:
        model = Capture()
        with (
            TemporaryDirectory() as directory,
            patch.dict(os.environ),
            patch("backend.wiki.main.application_connection", return_value=None),
            patch("backend.wiki.main.ApplicationModel", return_value=model),
            patch("backend.wiki.main.ChatService", wraps=ChatService) as chat,
            patch("backend.wiki.main.KnowledgeWorker", wraps=KnowledgeWorker) as worker,
            patch("backend.wiki.application.material_intake.prepare_batches", wraps=prepare_batches) as batches,
        ):
            os.environ.pop("WIKI_BATCH_CHARS", None)
            root = Path(directory).resolve()
            web = PrivateWebRoot(root / "合成")
            app = create_app(private_web=web) if private else create_fixture_app(data_dir=root, sample_root=root / "unused")
            with TestClient(app, base_url="http://127.0.0.1") as client:
                accepted = client.post("/api/v1/runs", headers={"Idempotency-Key": "fixture"},
                                       files={"files": ("合成材料.md", NOTICE.encode())},
                                       data={"confirmed": "true"})
                self.assertEqual(accepted.status_code, 202, accepted.text)
                run_id = accepted.json()["run_id"]
                url = "/api/v1/runs/" + run_id
                self.assertEqual(client.get(url + "/events").status_code, 200)
                self.assertEqual(client.get(url).json()["run"]["status"], "ready")
                citation = client.get(url + "/citations/d0001-c0001")
                self.assertEqual(citation.status_code, 200)
                self.check_evidence(citation.json())
                self.assertEqual(batches.call_args.kwargs["batch_chars"], 6000 if private else 3000)
                run = worker.call_args.args[1]
                self.assertEqual([(b.batch_id, f.doc_id, f.segment, f.start, f.end, f.citation_ids)
                                  for b in run.batches for f in b.fragments],
                                 [("b0001", "d0001", 1, 1, 1, ("d0001-c0001",))])
                assert client.portal
                client.portal.call(ask, chat.call_args.args[1], run_id)
                schema = (web.data if private else root) / "runs" / run_id / "wiki" / "_schema.md"
                observed = {"规范": fingerprint(schema.read_text(encoding="utf8"))}

        self.assertEqual(set(model.first), {"builder", "extractor", "resolver", "analyzer",
                                            "organizer", "analyst", "baseline"})
        for role, request in model.first.items():
            with self.subTest(role=role):
                self.check_tools(role, request)
            task = json.loads(str(request.messages[1]["content"]))
            static = ""
            if role == "builder":
                self.assertEqual(task["batches"], [{"batch_id": "b0001", "path": "batches/b0001/"}])
                static = task["任务"]
            elif role == "organizer":
                self.assertEqual(task["原文目录"], "batches/")
                self.assertEqual(task["原文查阅"], "仅按需查读本次获准挂载的原件。")
            elif role in ("analyst", "baseline"):
                self.check_question(role, task)
                static = task["只读挂载说明"]
            observed[role] = fingerprint(request.messages[0]["content"], request.tools, static)
        return observed

    def test_product_assembly_after_migration(self) -> None:
        self.maxDiff = None
        # 评测路由和工具说明在模块导入时定型，须从未启用评测的进程运行本测试。
        self.assertFalse(BANK_EVAL, "请在未启用银行评测的进程中运行双入口捕获。")
        self.assertIn(os.environ.get("WIKI_BANK_EVAL", ""), ("", "0"))
        build_25 = {
            **MIGRATED,
            "extractor": "ae56d30a4163abcdd8f4c027", "resolver": "b34ac38513afc34b9209b2fa",
            "analyzer": "e00f7c4b737c3ca4653dc43d", "organizer": "4f36c36842d62a6a03eb5051",
        }
        # 两个产品入口捕获一致。仅纳入知识规范、角色业务表述、检索说明和问答知识挂载的修订。
        build_26 = {
            **build_25,
            "规范": "bcf8da9812d7cef267b7fb63",
            "extractor": "cde20bc89adfffadce202858", "resolver": "ae1c17447d6e3395c1255558",
            "analyzer": "84159ca13d1e6ca5a47dfcbc", "organizer": "24589ecffea33120440050f9",
            "analyst": "79a7497cf96dc4621fc9bb2d",
        }
        self.assertEqual({k for k in MIGRATED if MIGRATED[k] != PRIVATE[k]},
                         {"规范", "builder", "extractor", "resolver"})
        self.assertEqual({k for k in build_25 if build_25[k] != MIGRATED[k]},
                         {"extractor", "resolver", "analyzer", "organizer"})
        self.assertEqual({k for k in build_25 if build_25[k] == ORDINARY[k]}, {"analyst"})
        self.assertEqual({k for k in build_26 if build_26[k] != build_25[k]},
                         {"规范", "extractor", "resolver", "analyzer", "organizer", "analyst"})
        expected = {**build_26, "builder": "2ebf41b28dee79c300912f00", "resolver": "affe27dc1ee391794bba39d0"}
        for private in (False, True):
            with self.subTest(private=private):
                self.assertEqual(self.capture(private), expected)
