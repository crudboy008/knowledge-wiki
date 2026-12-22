"""覆盖接口文档中的类型联合和可选说明。"""

import io
import sys
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import Mock, patch

from scripts import contract_types


class ContractTypesTest(unittest.TestCase):
    def test_type_array_generates_union(self) -> None:
        self.assertEqual(contract_types.ts_type({"type": ["integer", "null"]}), "number | null")
        self.assertEqual(contract_types.ts_type({"type": ["string", "null"]}), "string | null")
        self.assertEqual(
            contract_types.ts_type({"type": ["string", "null"], "enum": ["confirmed", None]}),
            '"confirmed" | null',
        )

    def test_generate_current_contract_without_optional_descriptions(self) -> None:
        target = Mock(spec=Path)
        with (
            patch.object(sys, "argv", ["contract_types"]),
            patch.object(contract_types, "TARGET", target),
            redirect_stdout(io.StringIO()),
        ):
            contract_types.main()

        target.write_text.assert_called_once()
        call = target.write_text.call_args
        assert call is not None
        code = call.args[0]
        self.assertIn("preview_digest: string | null", code)
        self.assertIn("elapsed_ms: number | null", code)
        self.assertIn("export type KnowledgeGraph = {\n  nodes: Array<GraphNode>\n  edges: Array<GraphEdge>\n}", code)
        self.assertIn("\n\nexport type GraphNode = {", code)
        self.assertIn("\n  metric?: GraphMetric\n", code)


if __name__ == "__main__":
    unittest.main()
