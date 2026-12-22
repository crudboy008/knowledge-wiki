"""核对版本指向、运行正文和导览，所有问答请求均使用合成资料与进程内模型。"""

import importlib.util
import json
import sys
from asyncio import Event
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from pathlib import Path
from shutil import copyfile, copytree
from tempfile import NamedTemporaryFile, TemporaryDirectory
from threading import Barrier
from types import ModuleType
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import patch

from backend.tests.release_fixture import prepare_release
from backend.tests.test_inquiry_runtime import _Script, _frames
from backend.wiki import main
from backend.wiki.application.inquiry_port import HistoryTurn, InquiryRequest
from backend.wiki.application.material_intake import MaterialIntake
from backend.wiki.domain.materials import BuildSelection, BuiltinSample, SourceInput
from backend.wiki.infrastructure.knowledge_store import KnowledgeStore
from backend.wiki.infrastructure.version_reader import VersionReader
from backend.wiki.private_web import PrivateWebRoot
from backend.wiki.runtime.build_graph import BuildGraph
from backend.wiki.runtime.inquiry import InquiryEngine
from backend.wiki.runtime.loop import ToolLoop
from backend.wiki.runtime.prompts import product
from backend.wiki.runtime.protocol import RuntimeFailure
from scripts.export_prompt_guide import export_guide, guide_html

# 迁移前从实际常量提取的完整 UTF-8 正文摘要。
_BEFORE = {
    "构建规划系统指令": "37790e33dcbdc711194baa394e5c4d1b62364cf8e283a52bbc558d87acdff529",
    "构建规划任务": "86c50112623685dac49f02dfd402652e2f2fed21e9fd7d127a22ca1ab58a5715",
    "extractor": "989ac5b35f8708ad9c0da9ee45ef6e497420284f1219b89bd350cd946b315bbf",
    "resolver": "434079645de1dd4a48ed8009dccda5031c658bdad9008d8060519fe1cfb242be",
    "analyzer": "36d8f088b0077fe105578b704969b6630803953f84cdcf95b2a4be916eddfcf3",
    "organizer": "04bd5e75b7c4f49a423216bc7b6fc3d5688c28fcdde0d0c2d4bfee8867a96557",
    "共同指令": "d6dc51b1310a6845ceef725e97cd5e3e787b222eb176e051a9cf3ccf83bcb24b",
    "原文问答": "3653c1352ec03652df40a92a8d98a177f31aa92832d6d7793f94e9bf4855fd54",
    "原文挂载": "6e5d10d246b62c5881e1067ab940c70ea64052cf527f6b6f654ba1a34e527948",
    "查证摘要": "da18002a7f2f27b74985c8818767cb7202705d6002422e6345587636d39f7f61",
    "知识规范": "d5a305b02e62260ffe3e4951fe61be4522d2d2a7939fc83679e083d08a03255c",
    "知识库问答": "290e43d9ac8fce63b939eda72686513df410795bb4db2db86d2d338fb32ed067",
    "引用要求": "f45b87fe86650090cfab1ed041f58af930a7f8014ca5eb0d8cff201cffcfef31",
    "条件追问": "ece47cfac9ff283e000ae8b4389f7e19f2ddb1f821550f093489f9a013a8e4db",
    "知识库挂载": "6115f4ec5d0825ff74299ce065c05753e43ff0694b5868a7536b671c8a3c6a55",
}


class PromptVersionTests(TestCase):
    def setUp(self) -> None:
        data = TemporaryDirectory()
        self.addCleanup(data.cleanup)
        self.root = Path(data.name)
        self.pointer = self.root / "当前版本.txt"
        self.pointer.write_text("v1.0.0\n", encoding="utf-8")
        self.folder = self.root / "v1.0.0"
        copytree(product.PROMPT_ROOT / "v1.0.0", self.folder)

    def test_first_version_texts_match_pre_migration_baseline(self) -> None:
        historical = self._import_with_isolated_default_root()
        copytree(self.folder, historical.PROMPT_ROOT / self.folder.name)
        copyfile(self.pointer, historical.PROMPT_ROOT / self.pointer.name)
        active = historical.ACTIVE_PROMPTS
        texts: dict[str, str] = {
            "构建规划系统指令": historical.PLANNER_SYSTEM,
            "构建规划任务": historical.PLANNING_TASK,
            **historical.SYSTEM,
            "共同指令": historical.DOMAIN,
            "原文问答": historical.RAW,
            "原文挂载": historical.RAW_MOUNT,
            "查证摘要": historical.SUMMARY,
            "知识规范": historical.SCHEMA,
            "知识库问答": active.text("analyst"),
            "引用要求": active.text("analyst", "引用要求"),
            "条件追问": historical.WIKI_FOLLOW_UP,
            "知识库挂载": historical.WIKI_MOUNT,
        }
        for name, expected in _BEFORE.items():
            with self.subTest(text=name):
                self.assertEqual(sha256(texts[name].encode("utf-8")).hexdigest(), expected)
        self.assertEqual(active.text("baseline", "引用要求"), texts["引用要求"])
        self.assertEqual(historical.SYSTEM["organizer"].count(historical.DOMAIN), 1)

    def test_new_version_keeps_other_roles_and_has_no_industry_presets(self) -> None:
        before = product.load_prompt_version(self.root)
        active = product.ACTIVE_PROMPTS
        self.assertEqual(active.version, "v1.1.0")
        self.assertEqual(active.roles.keys(), before.roles.keys())
        for name, role in active.roles.items():
            with self.subTest(role=name):
                if name not in {"resolver", "builder"}:
                    self.assertEqual(role, before.roles[name])
                for section in role.sections.values():
                    for preset in ("并购", "尽职调查", "交易团队", "squarespace", "permira", "个贷", "银行制度"):
                        self.assertNotIn(preset, section.casefold())

        before_gate = "只有全部冻结问题都查证完毕才能进入核查。"
        active_gate = (
            "集中解疑者从本轮统一疑问清单选出优先级最高的十项，不足十项时全部入选。"
            "只需查完本轮入选问题即可进入核查，未入选问题原样保留。"
        )
        self.assertIn(before_gate, before.text("builder"))
        self.assertEqual(product.PLANNER_SYSTEM, before.text("builder").replace(before_gate, active_gate))
        self.assertEqual(product.PLANNING_TASK, before.text("builder", "固定任务说明"))
        self.assertIn("优先级最高的十项", product.SYSTEM["resolver"])
        self.assertIn("查完本轮入选问题即提交完成", product.SYSTEM["resolver"])

    def test_product_entrypoints_share_versioned_plan(self) -> None:
        source = SourceInput("合成资料.txt", "用于核对两种入口。".encode())
        store = KnowledgeStore(self.root / "测试库")
        self.addCleanup(store.close)
        intake = MaterialIntake(store, {"demo": BuiltinSample("合成资料", (source,))})
        accepted = intake.accept(BuildSelection(True, sample_id="demo"), "合成测试版")
        run = intake.start(accepted.run.run_id)
        script = _Script()
        with patch.object(main, "BANK_EVAL", False):
            for private_web in (None, PrivateWebRoot(self.root / "专用根目录")):
                loop = ToolLoop(script, general_materials=main._general_prompts(private_web),
                                private_build=private_web is not None)
                graph = BuildGraph(loop)
                self.assertEqual(graph._planner_system, product.ACTIVE_PROMPTS.text("builder"))
                task = json.loads(graph._planning_task(run))
                self.assertEqual(task["任务"], product.ACTIVE_PROMPTS.text("builder", "固定任务说明"))
        self.assertEqual(script.requests, [])

    def test_selects_only_the_version_named_in_the_pointer(self) -> None:
        latest = self.root / "v1.1.0"
        copytree(self.folder, latest)
        role = latest / "08-查证摘要.md"
        text = role.read_text(encoding="utf-8").replace("单个未完成问题", "当前未完成问题", 1)
        text = text.replace("只根据本次提供的可见材料", "测试版本使用可见材料", 1)
        # 检查 Windows 换行和 UTF-8 BOM 不进入模型正文。
        role.write_text(text, encoding="utf-8-sig", newline="\r\n")
        self.assertEqual(product.load_prompt_version(self.root).text("summary"), product.SUMMARY)
        self.pointer.write_text("v1.1.0\n", encoding="utf-8-sig", newline="\r\n")
        version = product.load_prompt_version(self.root)
        self.assertEqual(version.version, "v1.1.0")
        self.assertEqual(version.text("summary"), product.SUMMARY.replace("只根据本次提供的可见材料", "测试版本使用可见材料"))
        self.assertNotIn("\r", version.text("summary"))

    def test_rejects_invalid_pointer_and_missing_or_incomplete_version(self) -> None:
        for invalid in ("", "v1.0", "v01.0.0", "../v1.0.0", r"v1.0.0\..\v1.0.0", "v1.0.0 \n", "v1.0.0\nv1.1.0"):
            with self.subTest(value=invalid):
                self.pointer.write_text(invalid, encoding="utf-8")
                with self.assertRaisesRegex(ValueError, "当前版本.txt"):
                    product.load_prompt_version(self.root)
        self.pointer.write_text("v2.0.0\n", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "版本目录不存在"):
            product.load_prompt_version(self.root)
        self.pointer.unlink()
        with self.assertRaisesRegex(ValueError, "当前版本.txt"):
            product.load_prompt_version(self.root)
        self.pointer.write_text("v1.0.0\n", encoding="utf-8")
        role = self.folder / "01-构建规划.md"
        role.unlink()
        with self.assertRaisesRegex(ValueError, "01-构建规划.md"):
            product.load_prompt_version(self.root)
        role.write_text("# 构建规划\n\n简述\n\n操作简述：动作\n\n", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "系统指令"):
            product.load_prompt_version(self.root)

    def _import_with_isolated_default_root(self) -> ModuleType:
        module_file = self.root / "隔离项目" / "backend" / "wiki" / "runtime" / "prompts" / "product.py"
        module_file.parent.mkdir(parents=True)
        copyfile(product.__file__, module_file)
        module_name = f"{product.__package__}._isolated_product"
        spec = importlib.util.spec_from_file_location(module_name, module_file)
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        with patch.dict(sys.modules, {module_name: module}):
            spec.loader.exec_module(module)
        return module

    def test_alternate_root_loads_when_default_version_is_missing(self) -> None:
        module = self._import_with_isolated_default_root()
        self.assertFalse(module.PROMPT_ROOT.exists())
        self.assertEqual(module.load_prompt_version(self.root).version, self.folder.name)
        with self.assertRaisesRegex(ValueError, "当前版本.txt"):
            getattr(module, "ACTIVE_PROMPTS")

    def test_first_runtime_access_uses_one_version_across_threads(self) -> None:
        module = self._import_with_isolated_default_root()
        copytree(self.folder, module.PROMPT_ROOT / self.folder.name)
        pointer = module.PROMPT_ROOT / self.pointer.name
        copyfile(self.pointer, pointer)
        barrier = Barrier(4, timeout=5)

        def read_version(_: int) -> object:
            barrier.wait()
            return module.ACTIVE_PROMPTS

        with patch.object(module, "load_prompt_version", wraps=module.load_prompt_version) as load:
            with ThreadPoolExecutor(max_workers=4) as executor:
                versions = list(executor.map(read_version, range(4)))
            load.assert_called_once_with()

        pointer.write_text("v2.0.0\n", encoding="utf-8")
        self.assertTrue(all(version is module.ACTIVE_PROMPTS for version in versions))
        self.assertEqual(module.SUMMARY, module.ACTIVE_PROMPTS.text("summary"))
        with self.assertRaisesRegex(ValueError, "版本目录不存在"):
            module.load_prompt_version()

    def test_escaped_inline_json_and_stale_guide_check(self) -> None:
        template = self.root / "模板.html"
        prefix, suffix = '<script type="application/json">', "</script>"
        template.write_text(f"{prefix}__PROMPT_DATA__{suffix}", encoding="utf-8")
        self.assertRaisesRegex(ValueError, "缺失", export_guide, self.root, template, check=True)
        injected = "</script><tag>&\u2028\u2029"
        role = self.folder / "08-查证摘要.md"
        role.write_text(role.read_text(encoding="utf-8").replace("不调用工具。", injected), encoding="utf-8")
        prompts = product.load_prompt_version(self.root)
        output = export_guide(self.root, template, check=False)
        html = output.read_text(encoding="utf-8")
        payload = html.removeprefix(prefix).removesuffix(suffix)
        self.assertNotIn("<", payload)
        self.assertNotIn(">", payload)
        self.assertNotIn("&", payload)
        self.assertNotIn("\u2028", payload)
        self.assertNotIn("\u2029", payload)
        data = json.loads(payload)
        self.assertEqual(data["version"], "v1.0.0")
        self.assertEqual(data["roles"], [
            {
                "title": role.title,
                "summary": role.summary,
                "file": f"v1.0.0/{role.filename}",
                "sections": [{"title": name, "text": text} for name, text in role.sections.items()],
            }
            for role in prompts.roles.values()
        ])
        self.assertIn(injected, data["roles"][-2]["sections"][0]["text"])
        self.assertEqual(export_guide(self.root, template, check=True), output)
        role.write_text(role.read_text(encoding="utf-8").replace(injected, "不调用工具。"), encoding="utf-8")
        self.assertRaisesRegex(ValueError, "尚未同步", export_guide, self.root, template, check=True)
        self.assertEqual(output.read_text(encoding="utf-8"), html)
        for invalid in (prefix + suffix, "__PROMPT_DATA____PROMPT_DATA__"):
            self.assertRaisesRegex(ValueError, "占位符", guide_html, invalid, prompts)

    def test_write_failure_closes_temp_file_before_cleanup(self) -> None:
        template = self.root / "模板.html"
        template.write_text("__PROMPT_DATA__", encoding="utf-8")
        output = export_guide(self.root, template, check=False)
        previous = output.read_bytes()
        stream = NamedTemporaryFile(mode="w", encoding="utf-8", dir=self.root, delete=False)
        writing_error = OSError("模拟导览写入失败")
        temp_path = Path(stream.name)
        unlink = Path.unlink

        def refuse_open_file(path: Path, missing_ok: bool = False) -> None:
            if path == temp_path and not stream.closed:
                raise PermissionError("临时文件仍打开")
            unlink(path, missing_ok=missing_ok)

        with (patch("scripts.export_prompt_guide.NamedTemporaryFile", return_value=stream),
              patch.object(stream, "write", side_effect=writing_error),
              patch.object(Path, "unlink", refuse_open_file),
              self.assertRaises(OSError) as caught):
            export_guide(self.root, template, check=False)

        self.assertIs(caught.exception, writing_error)
        self.assertFalse(temp_path.exists())
        self.assertEqual(output.read_bytes(), previous)


class ProductQuestionAssemblyTests(IsolatedAsyncioTestCase):
    async def test_versioned_texts_used_in_model_requests_and_history_only_applies_to_wiki(self) -> None:
        data = TemporaryDirectory()
        self.addCleanup(data.cleanup)
        store = KnowledgeStore(Path(data.name))
        self.addCleanup(store.close)
        source = SourceInput("测试材料.txt", "合成资料。".encode())
        intake = MaterialIntake(store, {"demo": BuiltinSample("测试资料", (source,))})
        accepted = intake.accept(BuildSelection(True, sample_id="demo"), "合成测试版")
        run = intake.start(accepted.run.run_id)
        store.publish(run.run_id, prepare_release(store.path(run.run_id), run))
        script = _Script(*(_frames("资料未提供。") for _ in range(3)))
        engine = InquiryEngine(ToolLoop(script, general_materials=True), VersionReader(store))
        previous = (HistoryTurn("上一轮问题？"),)
        question = "本轮查什么？"

        async def emit(_: str) -> None:
            pass

        await engine.answer(InquiryRequest(run.run_id, "wiki", question), emit, Event())
        await engine.answer(InquiryRequest(run.run_id, "wiki", question, previous), emit, Event())
        with self.assertRaises(RuntimeFailure) as forbidden:
            await engine.answer(InquiryRequest(run.run_id, "raw", question, previous), emit, Event())
        self.assertEqual(forbidden.exception.code, "FORBIDDEN")
        await engine.answer(InquiryRequest(run.run_id, "raw", question), emit, Event())
        prompts = product.ACTIVE_PROMPTS
        wiki = prompts.text("analyst") + "\n" + prompts.text("analyst", "引用要求")
        raw = prompts.text("baseline") + "\n" + prompts.text("baseline", "引用要求")
        self.assertEqual([request.messages[0]["content"] for request in script.requests], [
            wiki, wiki + "\n" + prompts.text("analyst", "有历史提问时追加"), raw,
        ])
        tasks = [json.loads(str(request.messages[1]["content"])) for request in script.requests]
        self.assertEqual([task["只读挂载说明"] for task in tasks], [
            prompts.text("analyst", "只读挂载说明"), prompts.text("analyst", "只读挂载说明"),
            prompts.text("baseline", "只读挂载说明"),
        ])
        self.assertEqual([task.get("历史用户提问") for task in tasks], [None, [previous[0].question], None])
