"""二期报告的合成输入、静态断言和本地浏览器回归。"""

from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from scripts.bank_report_v2 import CHECKLIST, DETAILS, Obj, write_report


def sample_payload() -> Obj:
    excerpt = {
        "document": "合成条款甲", "version": "样例修订版", "start": 12, "end": 13,
        "excerpt": "登记后的工作日方可提交。\n第二条为独立分支。", "mapping": "可回查",
    }
    trace = [
        {"事件号": 1, "事件": "开始", "案例编号": "SYN-001", "版本编号": "合成演练库", "侧": "wiki"},
        {"事件号": 2, "事件": "工具", "工具": "search", "成功": True, "调用编号": "search-syn-1",
         "搜索词": "登记工作日", "指定文件": None, "命中数": 1, "命中": [{"页面": "模拟页", "行号": 12}]},
        {"事件号": 3, "事件": "工具", "工具": "read_lines", "成功": True, "调用编号": "read-syn-1",
         "页面": "模拟页", "实际起行": 12, "实际末行": 13, "正文": ["登记后的工作日方可提交。", "第二条为独立分支。"],
         "行段引证": [{"编号": "合成证据甲", "起行": 12, "末行": 13}]},
        {"事件号": 4, "事件": "模型回执", "模型轮次": 2, "本次新增工具事件": [2, 3], "输入词元": 240, "输出词元": 21},
        {"事件号": 5, "事件": "工具", "工具": "read_lines", "成功": False, "调用编号": "read-syn-2",
         "错误码": "模拟错误", "原因": "页次失效。"},
        {"事件号": 6, "事件": "终态", "状态": "done", "最终引用编号": ["合成证据甲"], "耗时毫秒": 480},
    ]
    covered = {"status": "measured", "matched": 1, "required": 1, "matched_groups": ["G1"]}
    empty = {"status": "measured", "matched": 0, "required": 1, "matched_groups": [], "reason": "样例已执行，未返回匹配依据。"}
    passed = {
        "number": 1, "status": "passed", "score": 94, "answer": "登记后的工作日可提交。[1]",
        "conclusion": "按登记后的工作日提交", "conditions": ["登记完成", "按工作日计算"],
        "reason": "核心结论正确，给出可回查依据。", "deductions": ["未解释无需同时完成第二分支。"],
        "scores": [{"label": "证据支持", "score": 20, "max": 20, "reason": "首条引文支持登记起算条件。"}],
        "metrics": {"search": covered, "read": covered, "cite": covered},
        "trace_status": "complete", "trace": trace,
        "citations": [{"label": "引用 1", "cid": "合成证据甲", "original": excerpt, **excerpt}],
        "timing": {"clock": "合成客户端", "outcome": "success", "first_visible_ms": 130, "terminal_ms": 480},
        "accounting": {
            "answer": {"requests": 2, "tool_calls": 3, "input_tokens": 240, "output_tokens": 21,
                       "cached_read_tokens": 80, "reasoning_tokens": 5, "missing_receipts": 0},
            "judge": {"requests": 1, "tool_calls": 0, "input_tokens": 100, "output_tokens": 16,
                      "missing_receipts": 0},
        },
        "expansion": {"assertions": []},
        "usage": {"首段可见耗时（毫秒）": 130, "交付耗时（毫秒）": 480, "问答输入词元": 240, "裁判输入词元": None},
    }
    failed = {
        "number": 2, "status": "veto", "score": 85, "answer": "没有登记也可以提交。所有分支均不需要登记。",
        "conclusion": "可跳过登记", "conditions": ["没有登记也可提交"], "reason": "样例回答跳过登记条件。",
        "veto_quotes": ["没有登记也可以提交。"], "veto_evidence": [excerpt], "deductions": ["遗漏已登记这一前提。"],
        "timing": {"clock": "合成客户端", "outcome": "success", "first_visible_ms": 150, "terminal_ms": 520},
        "accounting": {"answer": {"requests": 1, "input_tokens": 120, "missing_receipts": 1}},
        "expansion": {"assertions": [{"text": "所有分支均不需要登记。", "error": True, "reason": "超出原题范围并误述。"}]},
        "metrics": {"search": {"status": "not_searched", "reason": "本次直接读取。"}, "read": covered, "cite": empty},
        "trace_status": "partial", "trace": trace[2:4],
    }
    reference = {
        "expected_behavior": "直接回答，解释时间条件。", "original": "当天完成登记后可提交。",
        "revised": "从登记后的工作日起算。", "adopted": "revised", "reason": "按样例业务日期适用修订版的具体条文。",
        "conditions": ["适用对象为模拟甲类", "从业务日期所属的修订版取条文"], "evidence": [excerpt],
    }
    questions = [
        {"id": "SYN-001", "type": "基础事实", "question": "登记后哪天提交？\n只看甲类事项。", "planned_attempts": 3,
         "attempts": [passed, failed, {**passed, "number": 3}], "reference": reference,
         "stability": {"status": "fluctuating", "passed": 2, "compared": 3, "reason": "第 2 次遗漏关键条件。"},
         "evidence_groups": [{"id": "G1", "label": "登记与工作日起算", "sources": [excerpt]}],
         "observation": "三次题次均为本地合成样例。"},
        {"id": "SYN-002", "type": "版本冲突", "question": "丙类事项依哪一版办理？", "planned_attempts": 1,
         "attempts": [{"number": 1, "status": "review", "reason": "两版条文冲突，适用范围不足。",
                       "metrics": {"cite": {"status": "not_delivered"}}}],
         "reference": {**reference, "adopted": "unresolved", "reason": "两版均未确定丙类规则。"}},
        {"id": "SYN-003", "type": "边界处理", "question": "模拟材料缺失时如何处理？", "planned_attempts": 3,
         "attempts": [{"number": 1, "status": "system_failure", "reason": "本机合成的请求超时。",
                       "trace_status": "unavailable", "metrics": {"cite": {"status": "not_delivered"}},
                       "timing": {"clock": "合成客户端", "outcome": "failure", "terminal_ms": 850},
                       "accounting": {"answer": {"requests": 1, "missing_receipts": 1}, "judge": {"status": "not_run"}},
                       "raw_comparison": {"status": "failed", "answer": "原文侧合成片段。", "metrics": {"search": empty}}}],
         "observation": "第一轮模拟失败，后两轮为计划缺测。"},
        {"id": "SYN-004", "type": "基础事实", "question": "\n表格里的 <甲类> 对应哪条？\r\n原样复制。", "planned_attempts": 1,
         "attempts": [passed], "reference": reference},
    ]
    return {"batch_id": "SYNTHETIC-D24-D32", "title": "银行制度评测 · 合成样例",
            "scope": "本批用于验证离线报告。题目、资料、答案、分数和轨迹均由本机合成。",
            "metadata": {"知识库版本": "合成演练库", "裁判口径": "二期样例", "真实模型耗时": None}, "questions": questions}


class ReportTest(unittest.TestCase):
    def test_measurements_group_by_clock_and_outcome_and_preserve_denominators(self) -> None:
        payload = sample_payload()
        attempts = payload["questions"][0]["attempts"]
        attempts[2] = {**attempts[2], "timing": {"clock": "另一时钟", "outcome": "success",
                                                   "first_visible_ms": 25, "terminal_ms": 10}}
        # 第四题的回答计量与扩展标注均缺失，不能补零或计入分母。
        fourth = payload["questions"][3]
        fourth["attempts"] = [{"number": 1, "status": "passed", "answer": "只展示已提供的结果。"}]
        with TemporaryDirectory() as temp:
            left, right = (path.read_text(encoding="utf-8") for path in write_report(payload, Path(temp)))
        self.assertIn("合成客户端 · 执行成功 · 首段可见正文</th><td>2</td><td>0</td><td>140</td><td>150</td>", left)
        self.assertIn("合成客户端 · 执行失败 · 首段可见正文</th><td>0</td><td>1</td><td>未记录</td>", left)
        self.assertIn("合成客户端 · 执行失败 · 交付或失败</th><td>1</td><td>0</td><td>850</td><td>850</td>", left)
        self.assertIn("另一时钟 · 执行成功 · 首段可见正文</th><td>0</td><td>1", left)
        self.assertIn("160 / 480 · 33.3% · 有配对计量 2 · 未能配对 4 题次", left)
        self.assertIn("缺用量回执（次）</dt><dd>2 · 有记录 4 · 缺值 2 题次", left)
        self.assertIn("裁判用量</h3><p>明确未执行 1 题次。", left)
        self.assertIn("有回答 4 题次 · 已人工检查 3 题次 · 缺少可用标注 1 题次", left)
        self.assertIn("扩展错误条数 / 已检查题次</dt><dd>1 / 3", left)
        self.assertIn("证据标识 · 合成证据甲", right)
        self.assertIn("原始来源", right)
        self.assertIn("所有分支均不需要登记。", right)

    def test_independent_artifacts_preserve_missing_values_and_scores(self) -> None:
        payload = sample_payload()
        with TemporaryDirectory() as temp:
            directory = Path(temp)
            checklist, report = write_report(payload, directory)
            left, right = (path.read_text(encoding="utf-8") for path in (checklist, report))
            self.assertIn(f'{DETAILS}#SYN-002', left)
            self.assertIn(f'{CHECKLIST}#SYN-002', right)
            self.assertIn('id="SYN-004" data-case data-group="passed"', left)
            self.assertIn('id="SYN-003-2"', right)
            self.assertIn('id="SYN-003-3"', right)
            self.assertIn("0 / 1 · 0.0%", right)
            self.assertIn("未搜索", right)
            self.assertIn("未交付", right)
            self.assertIn("计划内缺测", right)
            self.assertIn("94 分", right)
            self.assertIn("20 / 20", right)
            self.assertIn("仅用于定位问题，不计入总分", right)
            self.assertIn("原文对照指标", left)
            self.assertIn("高分否决", left)
            self.assertIn("否决原句与条文依据", right)
            self.assertIn("暂", right)
            with self.assertRaises(FileExistsError):
                write_report(payload, directory)
            self.assertEqual(left, checklist.read_text(encoding="utf-8"))
            self.assertEqual(right, report.read_text(encoding="utf-8"))

    def test_discard_files_created_when_second_output_unavailable(self) -> None:
        with TemporaryDirectory() as temp:
            directory = Path(temp)
            existing = directory / DETAILS
            existing.write_text("先前的档案", encoding="utf-8")
            with self.assertRaises(FileExistsError):
                write_report(sample_payload(), directory)
            self.assertFalse((directory / CHECKLIST).exists())
            self.assertEqual("先前的档案", existing.read_text(encoding="utf-8"))

    def test_escape_user_text_and_redact_trace(self) -> None:
        payload = sample_payload()
        question = payload["questions"][0]
        question["question"] = '</script><img src="https://example.invalid/question.png">'
        question["attempts"][0]["trace"][0]["正文"] = ["<script>window.injected = true</script>"]
        question["attempts"][0]["trace"][0]["reasoning_content"] = "模拟私有字段值"
        question["attempts"][0]["trace"][0]["原因"] = "Authorization: Bearer SAMPLE-PRIVATE-12345"
        with TemporaryDirectory() as temp:
            left, right = (file.read_text(encoding="utf-8") for file in write_report(payload, Path(temp)))
            self.assertNotIn('<img src=', left)
            self.assertIn('&lt;img src=', left)
            self.assertNotIn('<script>window.injected', right)
            self.assertNotIn('模拟私有字段值', right)
            self.assertNotIn('SAMPLE-PRIVATE-12345', right)

    def test_reject_ambiguous_question_and_attempt_anchors(self) -> None:
        for invalid in ("duplicate", "bad_anchor", "collided_anchor", "duplicate_attempt"):
            with self.subTest(invalid=invalid), TemporaryDirectory() as temp:
                payload = sample_payload()
                first, second = payload["questions"][:2]
                if invalid == "duplicate":
                    second["id"] = first["id"]
                if invalid == "bad_anchor":
                    first["id"] = "bad\" href=\"remote"
                if invalid == "collided_anchor":
                    second["id"] = first["id"] + "-1"
                if invalid == "duplicate_attempt":
                    first["attempts"][2]["number"] = 1
                directory = Path(temp)
                with self.assertRaises(ValueError):
                    write_report(payload, directory)
                self.assertEqual([], list(directory.iterdir()))


class ReportBrowserTest(unittest.TestCase):
    def test_offline_navigation_and_copy_at_desktop_and_mobile_sizes(self) -> None:
        from playwright.sync_api import Error, expect, sync_playwright

        payload = sample_payload()
        original = payload["questions"][-1]["question"]
        with TemporaryDirectory() as temp, sync_playwright() as driver:
            checklist, details = write_report(payload, Path(temp))
            try:
                browser = driver.chromium.launch(channel="chrome", args=["--disable-background-networking"])
            except Error as error:
                if "not found" in str(error).lower() or "executable doesn't exist" in str(error).lower():
                    self.skipTest("本机缺少 Chrome")
                raise
            try:
                for width in (1440, 390):
                    with self.subTest(width=width):
                        context = browser.new_context(offline=True, viewport={"width": width, "height": 844})
                        errors: list[str] = []
                        requests: list[str] = []
                        context.on("request", lambda request: requests.append(request.url))
                        context.add_init_script('''Object.defineProperty(navigator, 'clipboard', {
                          configurable: true, value: {writeText: async (value) => { window.copied = value; }}
                        });''')
                        page = context.new_page()
                        page.on("pageerror", lambda error: errors.append(str(error)))
                        page.goto(checklist.as_uri())
                        expect(page.locator("#count")).to_have_text("当前显示 3 / 4 题")
                        expect(page.locator("#SYN-004")).to_be_hidden()
                        page.locator("#filter").select_option("all")
                        expect(page.locator("#count")).to_have_text("当前显示 4 / 4 题")
                        page.locator("#search").fill("丙类事项")
                        expect(page.locator("#count")).to_have_text("当前显示 1 / 4 题")
                        page.evaluate("location.hash = 'SYN-004'")
                        match = page.locator("#SYN-004")
                        expect(match).to_be_visible()
                        expect(page.locator("#count")).to_have_text("当前显示 2 / 4 题")
                        expect(match.locator("details.reference")).not_to_have_attribute("open", "")
                        match.get_by_text("参考答案与预期行为").click()
                        expect(match.get_by_text("从登记后的工作日起算。", exact=True)).to_be_visible()
                        match.get_by_role("button", name="复制原题").click()
                        expect(match.get_by_role("status")).to_have_text("已复制原题")
                        self.assertEqual(original, page.evaluate("window.copied"))
                        with page.expect_popup() as popup_info:
                            match.get_by_role("link", name="回答与判卷").click()
                        popup = popup_info.value
                        popup.on("pageerror", lambda error: errors.append(str(error)))
                        popup.wait_for_load_state()
                        self.assertEqual(details.as_uri() + "#SYN-004", popup.url)
                        expect(popup.locator("#SYN-004 [data-question]")).to_have_attribute("open", "")
                        expect(popup.locator("#SYN-004-1 details").first).to_have_attribute("open", "")
                        popup.locator("#SYN-004-1").get_by_text("逐步查读日志", exact=True).click()
                        expect(popup.locator("#SYN-004-1").get_by_text("12  登记后的工作日方可提交。", exact=False)).to_be_visible()
                        expect(popup.locator("#SYN-004-1").get_by_text("模型回执", exact=False).first).to_be_visible()
                        self.assertTrue(page.evaluate("document.documentElement.scrollWidth <= innerWidth"))
                        self.assertTrue(popup.evaluate("document.documentElement.scrollWidth <= innerWidth"))
                        self.assertEqual([], errors)
                        self.assertTrue(all(url.startswith("file:") for url in requests), requests)
                        context.close()
            finally:
                browser.close()


if __name__ == "__main__":
    unittest.main()
