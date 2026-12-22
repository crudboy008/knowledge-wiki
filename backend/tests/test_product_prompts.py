"""在正式切换前单独校验通用角色正文，不改变现有入口、历史样例或评测。"""

from unittest import TestCase

from backend.wiki.runtime import build_graph, inquiry
from backend.wiki.runtime.prompts import knowledge as old
from backend.wiki.runtime.prompts import product
from backend.wiki.runtime.schema import DRAFT_QUESTION_GUIDANCE


class ProductPromptTests(TestCase):
    def test_business_wording_changes_preserve_build_rules(self) -> None:
        self.assertEqual(product.RAW, old.general_prompt(inquiry._RAW))
        self.assertEqual(product.RAW_MOUNT, old.general_prompt(inquiry._RAW_MOUNT))
        self.assertEqual(product.PLANNING_TASK, old.general_prompt(build_graph._PLANNING_TASK))
        self.assertEqual(product.SYSTEM.keys(), old.SYSTEM.keys())
        extractor = product.SYSTEM["extractor"]
        self.assertIn("写入任何内容之前，先阅读它", extractor)
        self.assertIn("完整阅读批次目录中的每一份文档", extractor)
        for term in ("另加一条待解决问题", "适用对象", "例外", "依据", "判断标准", "仅当涉及法律可执行性"):
            self.assertIn(term, extractor)
        analyzer = product.SYSTEM["analyzer"]
        self.assertIn("完整读完本批原文", analyzer)
        self.assertIn("实际原文证实误提时可纠正或撤销", analyzer)
        self.assertIn("已有实体页的页首只可在已读并有原文依据时增补别名", analyzer)
        self.assertIn("其余页首由整理修订", analyzer)
        self.assertIn("如果输入涉及的主题没有任何现有记忆文件涵盖，就创建新文件", analyzer)
        self.assertNotIn("有需要时为尚无对应页面", analyzer)
        for removed_rule in ("去掉法律组织形式后缀", "英文人名按名在前、姓在后", "一个现实名称属于一个节点"):
            self.assertNotIn(removed_rule, product.SCHEMA + product.DOMAIN)
        organizer = product.SYSTEM["organizer"]
        self.assertIn("你运行一次", organizer)
        self.assertIn("你运行期间，没有其他智能体在写入", organizer)
        self.assertIn("确无可查证业务事实时", organizer)
        self.assertIn("单个文件写出后最多 102,400 字节", organizer)
        self.assertIn("规则或条款及其适用条件须一起保留", organizer)
        for role in ("analyzer", "organizer"):
            self.assertEqual(product.SYSTEM[role].count(product.DOMAIN), 1)
        for system in product.SYSTEM.values():
            self.assertIn("写入或编辑后读回改动", system)
            self.assertNotIn("互不依赖的搜索或读取可在同一轮", system)
            self.assertNotIn("无需重传未改正文", system)

    def test_selected_questions_follow_the_evidence_and_stop_on_technical_failure(self) -> None:
        resolver = product.SYSTEM["resolver"]
        for term in ("全部冻结", "按价值", "冻结顺序", "先交叉查阅知识库", "源文档", "实际收到的查读回执",
                     "不能转为材料不足", "查完本轮入选问题", "更正", "答案回链", "已生效处置计入本轮名额"):
            self.assertIn(term, resolver)
        self.assertIn("保留断点", product.PLANNER_SYSTEM)
        self.assertIn("不进入核查", product.PLANNER_SYSTEM)
        self.assertIn("优先级最高的十项", resolver)
        self.assertIn("不足十项时全部入选", resolver)
        self.assertIn("含原样保留的未入选问题", resolver)
        self.assertIn(DRAFT_QUESTION_GUIDANCE, product.SYSTEM["extractor"])
        self.assertIn("可按需查找、搜索、读取本次挂载", product.SYSTEM["organizer"])
        for text in (*product.SYSTEM.values(), product.SCHEMA, product.PLANNER_SYSTEM, product.PLANNING_TASK,
                     product.RAW, product.RAW_MOUNT, product.SUMMARY):
            for preset in ("并购", "尽职调查", "交易团队", "squarespace", "permira", "个贷", "银行制度"):
                self.assertNotIn(preset, text.lower())
        self.assertIn("不调用工具", product.SUMMARY)
        self.assertIn("不得", product.SUMMARY)

    def test_planner_and_resolver_change_only_approved_paragraphs(self) -> None:
        legacy = product.PROMPT_ROOT / "v1.0.0"
        resolver = product._role(legacy / "03-集中解疑.md", ("系统指令",)).sections["系统指令"]
        planner = product._role(legacy / "01-构建规划.md", ("系统指令", "固定任务说明")).sections["系统指令"]
        for old_text, new_text, allowed in (
            (old.general_prompt(build_graph._PLANNER_SYSTEM), planner, {5}),
            (old.general_prompt(old.SYSTEM["resolver"]), resolver, {3, 7, 13, 17}),
            (planner, product.PLANNER_SYSTEM, {5}),
            (resolver, product.SYSTEM["resolver"], {3, 17}),
        ):
            changed = {i for i, (a, b) in enumerate(zip(old_text.splitlines(), new_text.splitlines(), strict=True), 1)
                       if a != b}
            self.assertEqual(changed, allowed)
        self.assertIn("本轮最多处理 10 条", old.general_prompt(old.SYSTEM["resolver"]))
        self.assertIn("同等价值按冻结顺序", product.SYSTEM["resolver"])
        self.assertIn("没有尚未处理的问题时才提交完成", resolver)
        self.assertIn("只有全部冻结问题都查证完毕才能进入核查", planner)
        self.assertIn("只需查完本轮入选问题即可进入核查", product.PLANNER_SYSTEM)
