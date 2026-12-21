"""三期正式文件入口。用合成材料区分编辑权限、实际查读和独立迁移保护。"""

from unittest import TestCase

from backend.tests import test_knowledge_shared as fixtures
from backend.wiki.runtime.build_files import execute_file, finish_build
from backend.wiki.runtime.files import FileTools, FinishFailure, LookupDenied, StaleRevision
from backend.wiki.runtime.markdown_edit import PageTextError
from backend.wiki.runtime.protocol import JsonObject
from backend.wiki.runtime.prompts.knowledge import SYSTEM
from backend.wiki.runtime.schema import BuildEdit, BuildGlob, BuildGrep, BuildRead, BuildWrite, Strict

_PATH = "wiki/entities/registration.md"
_OLD = "登记编号为 ZZ-001"
_NEW = "登记代码为 ZZ-001"


class AuthoredPageTests(TestCase):
    def setUp(self) -> None:
        self.fixture = fixtures.SharedKnowledgeTest()
        self.addCleanup(self.fixture.doCleanups)
        self.fixture.setUp()
        self.worker = self.fixture.worker
        self.count = 0

    def call(self, tools: FileTools, command: Strict) -> JsonObject:
        self.count += 1
        tools.begin_response()
        tools.set_call_id(f"合成调用-{self.count}")
        return execute_file(tools, command, lambda: None).data

    def writer(self, *, check: bool = False) -> FileTools:
        _, tools = self.fixture.open("analyzer" if check else "extractor", "b0003", public_build=True)
        self.call(tools, BuildRead(file_path="wiki/_schema.md"))
        self.call(tools, BuildGlob(pattern="**/*.md", path="wiki"))
        raw = self.call(tools, BuildRead(file_path="batches/b0003/d3.txt"))
        citations = raw["citations"]
        assert isinstance(citations, list)
        self.fact = f"- {_OLD}。[{citations[0]}]"
        self.more = f"- 星桥交易于十月十七日完成。[{citations[0]}]"
        return tools

    def test_other_source_can_be_searched_read_and_cited_but_not_claimed(self) -> None:
        other = "batches/b0002/d2.txt"
        for check in (False, True):
            with self.subTest(check=check):
                tools = self.writer(check=check)
                paths = self.call(tools, BuildGlob(path="batches", pattern="**/*.txt"))
                matches = paths["file_paths"]
                assert isinstance(matches, list)
                self.assertIn(other, matches)
                hits = self.call(tools, BuildGrep(path=other, pattern="ZZ-002"))
                self.assertTrue(hits["hits"])
                before = tools._draft_evidence()
                raw = self.call(tools, BuildRead(file_path=other))
                self.assertNotIn("question_file_path", raw)
                citations = raw["citations"]
                assert isinstance(citations, list) and isinstance(citations[0], str)
                self.assertNotIn(citations[0], before)
                tools.begin_response()
                self.assertIn(citations[0], tools._draft_evidence())
                if not check:
                    self.call(tools, BuildWrite(file_path=_PATH, content=(
                        f"# 主体登记\n{self.fact}\n- 另一来源确认乙事项。[{citations[0]}]")))
                else:
                    self.call(tools, BuildRead(file_path=_PATH))
                self.assertEqual(self.finish(tools)["fragments"], list(self.worker._batches["b0003"]))

    def test_read_access_does_not_give_other_source_write_authority(self) -> None:
        tools = self.writer()
        raw = self.call(tools, BuildRead(file_path="batches/b0002/d2.txt"))
        for path in ("wiki/metrics/metrics-d2.md", "wiki/relations/relations-d2.md",
                     "wiki/open_questions/questions-d2.md", "batches/b0002/d2.txt"):
            with self.subTest(path=path), self.assertRaises(LookupDenied):
                self.call(tools, BuildWrite(file_path=path, content=f"# 登记\n{self.fact}"))
        self.assertTrue(raw["citations"])

    def create(self, tools: FileTools) -> None:
        self.call(tools, BuildWrite(file_path=_PATH, content=f"# 主体登记\n{self.fact}\n{self.more}"))

    def finish(self, tools: FileTools) -> JsonObject:
        tools.begin_response()
        return finish_build(tools, {"documents_filed": ["d3.txt"]} if tools.context.role == "extractor" else {},
                            lambda: None)

    def edit(self, tools: FileTools, old: str, new: str, *, all_matches: bool = False) -> None:
        self.call(tools, BuildEdit(file_path=_PATH, old_string=old, new_string=new, replace_all=all_matches))

    def test_create_edit_twice_and_finish_without_fabricated_read(self) -> None:
        tools = self.writer()
        before_reads, before_lookups = tuple(tools._reads), dict(tools._lookups)
        self.create(tools)
        self.edit(tools, _OLD, _NEW)
        self.edit(tools, _NEW, "主体登记编号为 ZZ-001")
        self.assertEqual(self.finish(tools)["pages"], ["registration"])
        self.assertIn("主体登记编号为 ZZ-001", "\n".join(self.worker._pages["registration"].lines))
        self.assertEqual(tools.changes().reads, before_reads)
        self.assertEqual(tools._lookups, before_lookups)
        self.assertNotIn("registration", tools._read_revisions)
        self.assertFalse(tools._exposed_ranges.get(("wiki", "registration")))

    def test_analyzer_must_read_prior_facts_but_not_reread_new_ones(self) -> None:
        self.create(self.writer())
        checker = self.writer(check=True)
        with self.assertRaises(FinishFailure):
            self.finish(checker)
        self.call(checker, BuildRead(file_path=_PATH))
        self.edit(checker, _OLD, _NEW)
        self.assertFalse(checker.missing_reads())
        self.finish(checker)
        self.assertFalse(checker._editable_read("registration"))

    def test_concurrent_change_revokes_authority_until_refreshed(self) -> None:
        first = self.writer()
        self.create(first)
        second = self.writer()
        self.call(second, BuildRead(file_path=_PATH))
        self.edit(second, "十月十七日", "十月十七日当天")
        with self.assertRaises(PageTextError):
            self.edit(first, _OLD, _NEW)
        self.call(first, BuildRead(file_path=_PATH))
        self.edit(first, _OLD, _NEW)
        body = "\n".join(self.worker._pages["registration"].lines)
        self.assertIn(_NEW, body)
        self.assertIn("十月十七日当天", body)

    def test_own_edit_does_not_grant_access_to_unread_neighbor(self) -> None:
        self.create(self.writer())
        tools = self.writer()
        page = self.worker._pages["registration"]
        row = page.lines.index(self.fact) + 1
        self.call(tools, BuildRead(file_path=_PATH, view_range=[row, row]))
        self.edit(tools, _OLD, _NEW)
        with self.assertRaises(StaleRevision):
            self.edit(tools, "十月十七日", "十月十七日当天")
        self.edit(tools, _NEW, _OLD)
        self.finish(tools)

    def test_noncontiguous_replace_all_keeps_unread_gap_and_its_evidence(self) -> None:
        writer = self.writer()
        tail = self.fact.replace("登记编号为", "登记编号另记为")
        self.call(writer, BuildWrite(file_path=_PATH, content=f"# 主体\n{self.fact}\n{self.more}\n{tail}"))
        tools = self.writer(check=True)
        for number in (2, 4):
            self.call(tools, BuildRead(file_path=_PATH, view_range=[number, number]))
        self.edit(tools, "登记编号", "主体编号", all_matches=True)
        with self.assertRaises(StaleRevision):
            self.edit(tools, "十月十七日", "十月十七日当天")
        with self.assertRaises(FinishFailure):
            self.finish(tools)
        self.assertEqual({item.span.start for item in tools._written_evidence["registration"]}, {2, 4})
        self.call(tools, BuildRead(file_path=_PATH, view_range=[3, 3]))
        self.finish(tools)

    def test_organizer_can_keep_already_read_citation_without_minting_another_read(self) -> None:
        self.create(self.writer())
        _, tools = self.fixture.open("organizer", public_build=True)
        self.call(tools, BuildRead(file_path=_PATH))
        before = dict(tools._lookups)
        self.edit(tools, _OLD, _NEW)
        self.edit(tools, _NEW, "主体代码为 ZZ-001")
        self.assertEqual(tools._lookups, before)
        self.assertFalse(tools._editable_read("registration"))

    def test_migration_still_needs_real_full_source_and_reread_target(self) -> None:
        writer = self.writer()
        old = "wiki/entities/star-old.md"
        self.call(writer, BuildWrite(file_path=old, content=f"# 旧称\n{self.fact}"))
        self.call(writer, BuildWrite(file_path=_PATH, content=(
            '---\nname: registration\ndescription: 合成登记\naliases: ["旧称","star-old"]\n---\n'
            f"# 主体登记\n{self.more}"
        )))
        _, tools = self.fixture.open("organizer", public_build=True)
        self.call(tools, BuildRead(file_path=old))
        self.call(tools, BuildRead(file_path=_PATH))
        self.edit(tools, self.more, self.more + "\n" + self.fact)
        move = BuildWrite(file_path=old, content="MOVED TO [[registration]]")
        with self.assertRaises(PageTextError) as denied:
            self.call(tools, move)
        self.assertIn("完整读", denied.exception.detail)
        self.assertIn(self.fact, self.worker._pages["star-old"].lines)
        self.call(tools, BuildRead(file_path=_PATH))
        self.call(tools, move)
        self.assertEqual(self.worker._pages["star-old"].lines, ("MOVED TO [[registration]]",))

    def test_role_instructions_include_reread_and_only_authors_have_drafts(self) -> None:
        for agent, prompt in SYSTEM.items():
            with self.subTest(agent=agent):
                self.assertIn("写入或编辑后读回改动", prompt)
                self.assertEqual("本批疑问草稿路径" in prompt, agent in ("extractor", "analyzer"))
