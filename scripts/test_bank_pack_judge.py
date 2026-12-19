"""判卷通用入口的离线回归，固定问答与代替裁判全在临时目录内。"""

import asyncio
import contextlib
import hashlib
import io
import json
import tempfile
from pathlib import Path
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch

from scripts import bank_judge as judge
from scripts.bank_pack import load_pack
from scripts.bank_run import _citation_locations


def write_rows(path: Path, values: list[judge.Obj]) -> None:
    path.write_text("".join(json.dumps(value, ensure_ascii=False) + "\n" for value in values), encoding="utf8")


class PackJudgeTest(IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.pack = root / "评测包"
        self.run_dir = root / "本轮运行"
        self.run_dir.mkdir()
        body_dir = self.pack / "自定义正文"
        body_dir.mkdir(parents=True)
        body = body_dir / "R7_测试规程.md"
        body.write_text("第一句。第二句。\n下一段。\n", encoding="utf8")
        names = ["训练-一", "训练-二", "训练-未答"]
        self.questions = [{"案例编号": name, "测试问题": f"{name}怎么处理？"} for name in names]
        write_rows(self.pack / "原题.jsonl", self.questions)
        write_rows(self.pack / "逐题.jsonl", [
            {"案例编号": question["案例编号"], "建议组别": group,
             "题库记录": {**question, "预期答案": "请查制度。"}, "正文核对": []}
            for question, group in zip(self.questions, ("单数组", "双数组", "待处理组"), strict=True)
        ])
        (self.pack / "手册.md").write_text("模拟五维评分手册。", encoding="utf8")
        judge.write(self.pack / "评测包.json", {
            "格式版本": 1, "正文目录": "自定义正文", "盲测问题": "原题.jsonl",
            "逐题评分包": "逐题.jsonl", "裁判手册": "手册.md",
            "文件指纹": {path.relative_to(self.pack).as_posix(): judge.digest(path)
                     for path in self.pack.rglob("*") if path.is_file()},
        })
        self.suite = load_pack(self.pack)
        self.version = "r-offline"
        self.sources = {"d0001": {"文件名": body.name, "制度编号": "R7", "SHA256": judge.digest(body),
                                  "原文行数": 2, "标准行到原文的行列映射": [[1, 0, 4], [1, 4, 8], [2, 0, 4]]}}
        judge.write(self.run_dir / "评测包锁定.json", {"评测包指纹": self.suite.fingerprint, "指定已发布版本": self.version})
        judge.write(self.run_dir / "构建状态.json", {"status": "ready", "run_id": self.version})
        judge.write(self.run_dir / "执行摘要.json", {"状态": "遍历完成", "版本编号": self.version})
        judge.write(self.run_dir / "来源映射.json", {"版本编号": self.version, "资料": self.sources})
        self.answers: list[judge.Obj] = [{**question, "版本编号": self.version, "状态": "已回答", "回答": "请按规程办理。",
                         "引用": [], "引用原文定位": [], "内部检索轨迹": "裁判不可见"}
                        for question in self.questions[:2]]
        self.answers.append({**self.questions[2], "版本编号": self.version, "状态": "系统失败"})
        citation = {"cid": "c1", "doc_id": "d0001", "zh": {"start": 1, "end": 2, "excerpt": "第一句。\n第二句。"}}
        self.answers[0].update({"引用": [citation], "引用原文定位": _citation_locations([citation], self.sources)})
        self.answer_file = self.run_dir / "问答结果.jsonl"
        write_rows(self.answer_file, self.answers)

    async def test_check_is_read_only_and_accepts_pack_driven_question_count(self) -> None:
        output = io.StringIO()
        with patch.object(judge, "Sol") as server, contextlib.redirect_stdout(output):
            await judge.main(self.pack, self.run_dir)
        server.assert_not_called()
        self.assertEqual(json.loads(output.getvalue()), {"评测包指纹": self.suite.fingerprint, "版本编号": self.version,
                                                        "已核对题数": 3, "可判卷题数": 2})
        self.assertFalse((self.run_dir / "独立判卷").exists())

    def test_payload_checks_displayed_excerpt_across_standard_lines(self) -> None:
        key = self.answers[0]["案例编号"]
        data = judge.payload(self.suite.scores[key], self.answers[0], self.suite, sources=self.sources)
        self.assertEqual(data["逐题评分包"]["裁判通则"], "模拟五维评分手册。")
        self.assertNotIn("建议组别", data["逐题评分包"])
        self.assertNotIn("内部检索轨迹", json.dumps(data, ensure_ascii=False))
        self.assertTrue(data["随答案展示的引用与核对映射"][0]["摘录与行段一致"])
        location = {**self.answers[0]["引用原文定位"][0], "文件名": "../外部正文.md"}
        with self.assertRaisesRegex(ValueError, "文件名"):
            judge.payload(self.suite.scores[key], {**self.answers[0], "引用原文定位": [location]}, self.suite)

    def test_freeze_rejects_mutated_answer(self) -> None:
        judge.freeze(self.pack, self.run_dir, persist=True)
        frozen = judge.read(self.run_dir / "独立判卷" / "判前冻结.json")
        self.assertEqual(frozen["评测包指纹"], self.suite.fingerprint)
        self.assertEqual(frozen["输入摘要"][self.answer_file.name], hashlib.sha256(self.answer_file.read_bytes()).hexdigest())
        self.answers[0]["回答"] = "修改了答案。"
        write_rows(self.answer_file, self.answers)
        with self.assertRaisesRegex(ValueError, "冻结后"):
            judge.freeze(self.pack, self.run_dir)

    def test_rejects_mismatched_pack_version_and_answers(self) -> None:
        for filename, field, value in (
            ("评测包锁定.json", "评测包指纹", "旧包"),
            ("来源映射.json", "版本编号", "r-other"),
            ("来源映射.json", "资料", {}),
            ("构建状态.json", "status", "running"),
        ):
            with self.subTest(field=field):
                path = self.run_dir / filename
                original = judge.read(path)
                judge.write(path, {**original, field: value})
                with self.assertRaises(ValueError):
                    judge.freeze(self.pack, self.run_dir)
                judge.write(path, original)

        for answers in (
            [*self.answers, self.answers[0]],
            self.answers[:2],
            [{**self.answers[0], "测试问题": "改了题干"}, *self.answers[1:]],
            [{**self.answers[0], "版本编号": "其他版本"}, *self.answers[1:]],
        ):
            write_rows(self.answer_file, answers)
            with self.assertRaises(ValueError):
                judge.freeze(self.pack, self.run_dir)

    async def test_live_groups_only_answered_cases_after_freezing(self) -> None:
        async def check_group(name: str, keys: list[str], frozen: judge._FrozenRun, pause: asyncio.Event) -> None:
            self.assertTrue((frozen.output / "判前冻结.json").exists())
            self.assertTrue(set(keys) <= frozen.inputs.keys())

        with patch.object(judge, "group", AsyncMock(side_effect=check_group)) as group:
            await judge.main(self.pack, self.run_dir, live=True)
        self.assertEqual([call.args[:2] for call in group.await_args_list],
                         [("单数组", ["训练-一"]), ("双数组", ["训练-二"])])
