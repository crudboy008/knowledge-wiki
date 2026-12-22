"""合成材料检验知识规范、页面身份、工具提示和续接边界。"""

from dataclasses import replace
from hashlib import sha256
from typing import TypedDict, cast
from unittest import TestCase
from unittest.mock import patch

from backend.wiki.runtime import inquiry, knowledge_pages, schema
from backend.wiki.runtime.extraction_reuse import recognized_schema
from backend.wiki.runtime.files import PageInfo, ResolutionFailure
from backend.wiki.runtime.markdown_edit import page_info
from backend.wiki.runtime.prompts import knowledge as old, product
from backend.wiki.runtime.protocol import JsonObject


class _ToolFunction(TypedDict):
    name: str  # 工具名称
    description: str  # 工具提示说明
    parameters: JsonObject  # 工具参数规格


class CrossDomainPromptTests(TestCase):
    def test_identity_clues_do_not_impose_industry_types(self) -> None:
        self.assertIn("说明文件、文件规定的规则、文件介绍的活动及涉及的机构", product.SCHEMA)
        self.assertIn("对象类型示例有机构、个人、文档、规则、活动、产品和概念", product.SCHEMA)
        self.assertIn("示例不穷举", product.SCHEMA)
        self.assertIn("新建实体页在页首元数据之后先用一级标题", product.SCHEMA)
        self.assertIn("同名、同一简称或在资料中一起出现，都不能证明对象同一", product.SCHEMA)
        self.assertIn("只有原文支持、确实指向同一对象的写法才记为别名", product.SCHEMA)
        self.assertIn("每份合同文档，包括每份修订", product.SCHEMA)
        self.assertIn("具有实际约束力的条文逐字记录", product.SCHEMA)
        self.assertNotIn("shell_entity", product.SCHEMA)
        self.assertIn("对有独立身份的实体或文档，按规范核实指代对象", product.SYSTEM["organizer"])

    def test_document_name_is_distinct_from_the_mounted_identifier(self) -> None:
        guidance = product.SCHEMA
        self.assertIn("完整挂载文件名（含分段和消歧后缀）去掉 .txt 后的小写形式", guidance)
        self.assertIn("Example_Guide.txt 的两份文档", guidance)
        self.assertIn("d0001.txt 和 d0002.txt，节点编号分别是 d0001 和 d0002", guidance)
        self.assertIn("规范名被不同对象占用时", guidance)
        self.assertIn("使用未被占用的规范名，切勿覆盖已有页面", guidance)
        self.assertIn("文档页的一级标题写原文或登记名称", guidance)
        self.assertIn("一级标题直接写名称，不加指向本页的链接", guidance)
        self.assertIn("链接只填裸规范名", guidance)
        self.assertIn("正文事实中提到其他实体时", product.DOMAIN)

    def test_merging_preserves_migration_names_without_creating_source_aliases(self) -> None:
        self.assertIn("不能把来源文件名自动当作其中所述对象的别名", product.SCHEMA)
        organizer = product.SYSTEM["organizer"]
        self.assertIn("同名或共享简称本身不能证明是同一对象", organizer)
        self.assertIn("旧页标题、旧文件的裸规范名和全部既有别名", organizer)
        self.assertIn("技术变体只作为已确认同一对象的迁移旧称保留", organizer)
        self.assertIn("证实误归后由整理者在写迁移标记前单独订正", organizer)
        self.assertIn("迁移保留写标记时源页登记的全部旧称和别名", organizer)
        self.assertIn("把每个匹配项重新指向保留的规范名", organizer)

    def test_title_identity_and_type_follow_the_existing_format(self) -> None:
        # 同一批资料里的两个同名对象通过独立规范名和类型区分。
        for key, title, entity_type, alias in (
            ("bridge-event", "星桥", "活动", "星桥观测"),
            ("bridge-lab", "星桥", "观测站", "星桥站"),
            ("d0003", "Example_Guide.txt", "文档", "星桥活动通知"),
            ("d0005", "Example_Guide.txt", "文档", "北站活动通知"),
            ("d0004", "场地使用合同", "合同", "场地协议"),
        ):
            with self.subTest(key=key):
                existing = PageInfo(key, "entities", key)
                header = ("---", f"name: {key}", f'aliases: ["{alias}"]', "metadata:",
                          f"  type: {entity_type}", "---")
                created = page_info(existing, (*header, f"# {title}", "## 适用范围"))
                self.assertEqual((created.id, created.title, created.entity_type, created.aliases),
                                 (key, title, entity_type, (alias,)))
                legacy = page_info(existing, (*header, "## 适用范围"))
                self.assertEqual((legacy.id, legacy.title), (key, key))

    def test_recovery_accepts_exact_known_schema_and_rejects_unknown_content(self) -> None:
        previous_text = old.general_prompt(old.SCHEMA).replace("若涉及可执行性", "仅当涉及法律可执行性时")
        current = knowledge_pages.initial_pages(general_materials=True)["_schema"]
        with patch.object(product, "SCHEMA", previous_text):
            previous = knowledge_pages.initial_pages(general_materials=True)["_schema"]
        self.assertEqual(sha256(knowledge_pages.snapshot_bytes(previous)).hexdigest(),
                         "d614288e98dd41ef9dbdd08c13ad3a86a1fb7198678db7c8b5c97297c167d6ee")
        self.assertNotEqual(previous, current)
        self.assertTrue(recognized_schema(previous, current))
        self.assertTrue(recognized_schema(current, current))
        unknown = replace(previous, lines=(*previous.lines, "不受认可的内容"))
        self.assertFalse(recognized_schema(unknown, current))

    def test_feedback_and_summary_keep_the_evidence_conditions(self) -> None:
        definitions: dict[str, _ToolFunction] = {}
        for item in schema.build_tool_definitions("resolver"):
            function = cast(_ToolFunction, item["function"])
            definitions[function["name"]] = function
        self.assertEqual(definitions.keys(), {"glob", "grep", "read", "write", "edit", "finish"})
        grep = definitions["grep"]["description"]
        self.assertIn("引用前仍须读取对应原文或知识页", grep)
        self.assertIn("查原文须明确指定", grep)
        self.assertIn("具体缺少的文件、记录或其他依据", ResolutionFailure("missing_needed").detail)
        with patch("backend.wiki.runtime.files.BANK_EVAL", True):
            self.assertIn("具体文件、条款或披露信息", ResolutionFailure("missing_needed").detail)
        self.assertIn("本版实际登记", inquiry._PRODUCT_WIKI_MOUNT)
        self.assertIn("每个实体、合同或文档部分各有一个文件", inquiry._WIKI_MOUNT)
        for term in ("数值（含金额）、单位、日期与口径", "不得修改文件、改变问题状态、生成查读凭据", "不调用工具"):
            self.assertIn(term, product.SUMMARY)
