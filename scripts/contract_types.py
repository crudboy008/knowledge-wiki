"""从项目 OpenAPI 文档生成字段类型。跨字段状态约束仍由两端契约测试验证。"""

import argparse
import json
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parents[1]
TARGET = ROOT / "frontend/src/api/contracts.ts"


def ts_type(schema: dict[str, Any]) -> str:
    if "$ref" in schema:
        return str(schema["$ref"]).rsplit("/", 1)[-1]
    if "anyOf" in schema:
        return " | ".join(ts_type(part) for part in schema["anyOf"])
    if "enum" in schema:
        return " | ".join(json.dumps(value) for value in schema["enum"])
    if "const" in schema:
        return json.dumps(schema["const"])
    schema_type = schema["type"]
    if isinstance(schema_type, list):
        return " | ".join(ts_type({**schema, "type": part}) for part in schema_type)
    if schema_type == "string" and schema.get("format") == "binary":
        return "File"
    if schema_type == "array":
        # 固定长度的原文行范围保留元组长度，避免把缺少终点的行号当成有效范围。
        if "prefixItems" in schema and schema.get("minItems") == schema.get("maxItems") == len(schema["prefixItems"]):
            return "[" + ", ".join(ts_type(part) for part in schema["prefixItems"]) + "]"
        return f"Array<{ts_type(schema['items'])}>"
    if schema_type == "object":
        if "properties" not in schema and isinstance(schema.get("additionalProperties"), dict):
            return f"Record<string, {ts_type(schema['additionalProperties'])}>"
        rows = ["{"]
        for field, spec in schema["properties"].items():
            optional = "" if field in schema["required"] else "?"
            if "description" in spec:
                rows.append(f"  /** {spec['description']} */")
            rows.append(f"  {field}{optional}: {ts_type(spec)}")
        return "\n".join(rows + ["}"])
    return {"integer": "number", "string": "string", "boolean": "boolean",
            "null": "null"}[schema_type]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="仅检查类型是否已同步")
    options = parser.parse_args()
    source = (ROOT / "contracts/接口定义.yaml").read_text(encoding="utf-8")
    schemas = yaml.safe_load(source)["components"]["schemas"]
    parts = ["// 由 python -m scripts.contract_types 根据接口定义生成，请勿手改。"]
    for name, schema in schemas.items():
        declaration = f"export type {name} = {ts_type(schema)}"
        if "description" in schema:
            declaration = f"/** {schema['description']} */\n{declaration}"
        parts.append(declaration)
    code = "\n\n".join(parts) + "\n"
    if options.check:
        if not TARGET.is_file() or TARGET.read_text(encoding="utf-8") != code:
            raise SystemExit("前端字段类型与接口定义不同步，请重新生成并复核")
    else:
        TARGET.parent.mkdir(parents=True, exist_ok=True)
        TARGET.write_text(code, encoding="utf-8", newline="\n")
    print("接口字段类型已同步，结构数量", len(schemas))


if __name__ == "__main__":
    main()
