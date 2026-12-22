"""仅合成旧渠道的交叉核对。"""
import unittest

from backend.wiki.infrastructure.legacy_delivery import late_terminal, unsent
from backend.wiki.model_route import BANK_MODEL


class LegacyDeliveryTests(unittest.TestCase):
    def test_prior_generic_snapshot_requires_same_identity_and_byte_digest(self) -> None:
        from dataclasses import replace
        from unittest.mock import patch
        from backend.wiki.runtime.extraction_reuse import recognized_schema
        from backend.wiki.runtime.knowledge_pages import initial_pages
        from backend.wiki.runtime.prompts import knowledge as legacy

        with patch("backend.wiki.runtime.knowledge_pages.SCHEMA", legacy.general_prompt(legacy.SCHEMA)):
            prior = initial_pages()["_schema"]
        current = initial_pages(general_materials=True)["_schema"]
        self.assertNotEqual(prior, current)
        self.assertTrue(recognized_schema(prior, current))
        self.assertFalse(recognized_schema(replace(prior, lines=(*prior.lines, "改写")), current))
        self.assertFalse(recognized_schema(replace(prior, info=replace(prior.info, id="other")), current))

    def test_restored_working_schema_uses_current_draft_instructions_without_changing_input(self) -> None:
        from dataclasses import replace
        from pathlib import Path
        from unittest.mock import Mock, patch
        from backend.wiki.runtime.knowledge import KnowledgeWorker
        from backend.wiki.runtime.knowledge_pages import initial_pages

        worker = Mock(saved=None, _pages={}, _active=set(), _run=Mock(resume_segment=""), resume_committed=None)
        worker._loop.general_materials = True
        current = initial_pages(general_materials=True)["_schema"]
        old = replace(current, lines=("旧稿按证据列填写",))
        original = {"_schema": old}
        with patch("backend.wiki.runtime.knowledge.load_extraction",
                   return_value=(Mock(source="old", touched={}), original, {})):
            KnowledgeWorker.restore_extraction(worker, Path("synthetic"))
        self.assertEqual(original["_schema"], old)
        self.assertEqual(worker._commit.call_args.args[0]["_schema"], current)

    def test_requires_positive_unsent_evidence(self) -> None:
        status = dict(handed_to_transport=False, complete=False, gateway_http_status=None, upstream_status="未调用应用传输")
        self.assertTrue(unsent(status))
        for field in status:
            self.assertFalse(unsent({k: v for k, v in status.items() if k != field}))
        self.assertFalse(unsent(dict(status, handed_to_transport=True)))
        self.assertFalse(unsent(dict(status, gateway_http_status=200)))

    def test_only_unique_responding_route_with_full_audit_match(self) -> None:
        final = {"route_id": 17, "provider": "opencode-go", "host": "opencode.ai", "req": BANK_MODEL,
                 "status": 200, "model": BANK_MODEL.split("/", 1)[1], "served": BANK_MODEL, "effort": "high",
                 "swapped": False, "handed_on": False, "tries": 1, "in": 8, "out": 3, "cache_read": 7}
        row = dict(final, response_id="A", ep="/v1/chat/completions", providerKeyId="synthetic")
        self.assertEqual(late_terminal("A", [row], [final]), final)
        for candidates in ([], [row, dict(row, route_id=18)], [dict(row, response_id="B")],
                           [dict(row, status=499)], [dict(row, cache_read=6)], [dict(row, swapped=True)],
                           [row, dict(row, response_id="B")], [dict(row, handed_on=True)]):
            with self.assertRaises(ValueError):
                late_terminal("A", candidates, [final])
        with self.assertRaises(ValueError):
            late_terminal("A", [row], [final, dict(final, status=499)])
