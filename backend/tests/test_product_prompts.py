"""在正式切换前单独校验通用角色正文，不改变现有入口、历史样例或评测。"""

from unittest import TestCase

from backend.wiki.runtime import build_graph, inquiry
from backend.wiki.runtime.prompts import knowledge as old
from backend.wiki.runtime.prompts import product
from backend.wiki.runtime.schema import DRAFT_QUESTION_GUIDANCE


class ProductPromptTests(TestCase):
    def test_only_agreed_rules_differ_from_previous_general_version(self) -> None:
        self.assertEqual(product.SCHEMA, old.general_prompt(old.SCHEMA).replace(
            "若涉及可执行性", "仅当涉及法律可执行性时"))
        self.assertEqual(product.RAW, old.general_prompt(inquiry._RAW))
        self.assertEqual(product.RAW_MOUNT, old.general_prompt(inquiry._RAW_MOUNT))
        self.assertEqual(product.PLANNING_TASK, old.general_prompt(build_graph._PLANNING_TASK))
        self.assertEqual(product.SYSTEM.keys(), old.SYSTEM.keys())
        updated = {
            "analyzer": (
                ("请阅读 wiki/_schema.md（知识规范）并完整读完本批原文。局部改写须保留事实、历史、引证和未决冲突双方。"
                 "实际原文证实误提时可纠正或撤销该条事实，在本次核查中保留查证依据。", ""),
            ),
            "organizer": (
                ("局部合写、拆页或迁移后，逐项确认原事实、引证、历史和未决冲突双方仍完整。"
                 "确无可查证业务事实时，按真实候选整理目录和阅读指南，照常提交。", ""),
                ("可按需查找、搜索、读取本次挂载的 batches/（原文批次目录），原文只读。查原文时指定其授权路径。",
                 "无权访问原文。"),
                ("单个文件写出后最多 102,400 字节，计入页首和换行。需要拆分时按主题重新组织，"
                 "条款及其适用条件须一起保留。回读各页，核实相应事实、来源、历史及时间范围，更新目录和跨页链接。",
                 "任何文件都不得超过 100 KB。"),
            ),
        }
        for role in ("analyzer", "organizer"):
            unchanged = product.SYSTEM[role]
            for new, original in updated[role]:
                self.assertIn(new, unchanged)
                unchanged = unchanged.replace(new, original, 1)
            self.assertEqual(unchanged, old.general_prompt(old.SYSTEM[role]))
            self.assertEqual(product.SYSTEM[role].count(product.DOMAIN), 1)
        before = old.general_prompt(old.SYSTEM["extractor"]).splitlines()
        after = product.SYSTEM["extractor"].splitlines()
        changed = [(x, y) for x, y in zip(before, after, strict=True) if x != y]
        self.assertEqual(len(changed), 1)
        self.assertIn("归档限制性约定", changed[0][0])
        for term in ("另加一条待解决问题", "适用对象", "例外", "依据", "判断标准", "仅当涉及法律可执行性", "适用法律"):
            self.assertIn(term, changed[0][1])

    def test_all_questions_follow_the_evidence_and_stop_on_technical_failure(self) -> None:
        resolver = product.SYSTEM["resolver"]
        for term in ("全部冻结", "按价值", "冻结顺序", "先交叉查阅知识库", "源文档", "实际收到的查读回执",
                     "不能转为材料不足", "没有尚未处理的问题", "更正", "答案回链"):
            self.assertIn(term, resolver)
        self.assertIn("保留断点", product.PLANNER_SYSTEM)
        self.assertIn("不进入核查", product.PLANNER_SYSTEM)
        self.assertNotIn("最多处理 10", resolver)
        self.assertNotIn("未选入本轮", resolver)
        self.assertIn(DRAFT_QUESTION_GUIDANCE, product.SYSTEM["extractor"])
        self.assertIn("可按需查找、搜索、读取本次挂载", product.SYSTEM["organizer"])
        for text in (*product.SYSTEM.values(), product.SCHEMA, product.PLANNER_SYSTEM, product.PLANNING_TASK,
                     product.RAW, product.RAW_MOUNT, product.SUMMARY):
            for preset in ("并购", "尽职调查", "交易团队", "squarespace", "permira", "个贷", "银行制度"):
                self.assertNotIn(preset, text.lower())
        self.assertIn("不调用工具", product.SUMMARY)
        self.assertIn("不得", product.SUMMARY)

    def test_planner_and_resolver_change_only_approved_paragraphs(self) -> None:
        for old_text, new_text, allowed in (
            (old.general_prompt(build_graph._PLANNER_SYSTEM), product.PLANNER_SYSTEM, {5}),
            (old.general_prompt(old.SYSTEM["resolver"]), product.SYSTEM["resolver"], {3, 7, 13, 17}),
        ):
            changed = {i for i, (a, b) in enumerate(zip(old_text.splitlines(), new_text.splitlines(), strict=True), 1)
                       if a != b}
            self.assertEqual(changed, allowed)
        self.assertIn("本轮最多处理 10 条", old.general_prompt(old.SYSTEM["resolver"]))
        self.assertIn("同等价值按冻结顺序", product.SYSTEM["resolver"])
        self.assertIn("没有尚未处理的问题时才提交完成", product.SYSTEM["resolver"])
        self.assertIn("只有全部冻结问题都查证完毕才能进入核查", product.PLANNER_SYSTEM)
