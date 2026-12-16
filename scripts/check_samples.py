"""离线核对演示小样和辅助译稿。脚本及核对点不得进入模型输入目录。"""

import csv
import json
import re
from hashlib import sha256
from pathlib import Path
from typing import Any
from zipfile import ZipFile
from xml.etree import ElementTree

ROOT = Path(__file__).resolve().parents[1] / "samples"
SMALL = ("05", "07", "08")


def require(valid: bool, reason: str) -> None:
    if not valid:
        raise ValueError(reason)


def file_bytes(entry: dict[str, str], folder: str) -> bytes:
    path = (ROOT / entry["path"]).resolve()
    require(path.parent == ROOT / folder and path.is_file(), "资料路径错误或缺少文件")
    data = path.read_bytes()
    require(sha256(data).hexdigest() == entry["sha256"], f"{path.name} 摘要不符")
    return data


def mapped_lines(bounds: list[int], lines: list[str]) -> list[int]:
    start, end = bounds  # 一侧的物理行起止位置，含首尾
    require(type(start) is int and type(end) is int and 1 <= start <= end <= len(lines),
            "行号越界或类型错误")
    return list(range(start, end + 1))


def check_translation(doc: dict[str, Any]) -> int:
    key = doc["id"]  # 本地材料编号，与业务构建编号分开
    mapping = json.loads(file_bytes(doc["mapping"], "mappings"))
    for name in ("id", "source_url", "english", "chinese"):
        require(mapping[name] == doc[name], f"{key} 映射归属错误")
    en = file_bytes(doc["english"], "english").decode("utf-8").splitlines()
    zh = file_bytes(doc["chinese"], "chinese").decode("utf-8").splitlines()
    used_en: list[int] = []
    used_zh: list[int] = []
    identifiers: set[str] = set()
    for segment in mapping["segments"]:
        ident = segment["segment_id"]  # 离线段落编号
        require(ident not in identifiers and ident.startswith(key + "-"), "错版或重复映射")
        identifiers.add(ident)
        used_en.extend(mapped_lines(segment["en_range"], en))
        used_zh.extend(mapped_lines(segment["zh_range"], zh))
    require(used_en == list(range(1, len(en) + 1)), f"{key} 英文覆盖或次序错误")
    expected = [i for i, line in enumerate(zh, 1) if line.strip() and not (
        key in SMALL and (i in (1, 3) or re.fullmatch(r"\|(?:-+\|)+", line))
    )]
    require(used_zh == expected, f"{key} 中文正文覆盖或次序错误")
    if doc["original"]:
        file_bytes(doc["original"], "original")
    if key == "09":
        with ZipFile(ROOT / doc["original"]["path"]) as original:
            document = ElementTree.fromstring(original.read("word/document.xml"))
            paragraphs = ["".join(t.text or "" for t in p.iterfind(".//{*}t")).strip()
                          for p in document.iterfind(".//{*}p")]
        require(en == [p for p in paragraphs if p], "快报的段落或表格与原件不一致")
        require("约为 2.52 亿美元" in zh[5] and "2.354 亿美元" in zh[5] and "估算" in zh[5],
                "快报的估算、披露和单位应分开")
    if key == "10":
        raw = (ROOT / doc["original"]["path"]).read_text(encoding="utf-8-sig").splitlines()
        require(en == raw, "数据表英文定位文本发生变化")
        for left, right in zip(list(csv.reader(en))[1:], list(csv.reader(zh))[1:], strict=True):
            require(len(left) == len(right) == 9 and left[:-1] == right[:-1] and "合成" in right[-1],
                    "数据表的主体、代码、单位数值、空值或模拟标识错误")
    print(f"{key} {doc['title']}，英文 {len(en)} 行，中文 {len(zh)} 行，映射 {len(identifiers)} 段")
    return len(identifiers)


def check_preparation(expected: int) -> None:
    """使用正式的白名单和分批逻辑复核。不写业务库，不发送资料。"""
    from backend.wiki.domain.preparation import prepare_batches, prepare_document
    from backend.wiki.infrastructure.builtin_materials import load_builtin_samples

    sources = load_builtin_samples(ROOT)["demo"].documents
    documents = tuple(prepare_document(f"d{i}", src) for i, src in enumerate(sources, 1))
    prepared = prepare_batches("preflight", documents)
    evidence = [c for d in documents for c in d.citations]
    actual = [cid for batch in prepared.batches for fragment in batch.fragments
              for cid in fragment.citation_ids]
    require(len(evidence) == len(set(actual)) == expected, "编号重复或证据覆盖不完整")
    require(actual == [c.cid for c in evidence] and all(c.en for c in evidence),
            "批次顺序或双语定位不一致")
    for doc, zh, en in [(0, 63, (34, 35)), (1, 51, (39, 39)), (2, 87, (56, 56))]:
        require(any(c.zh == (zh, zh) and c.en == en for c in documents[doc].citations),
                "价格原文的双语定位已变化")
    require(all(set(item) == {"batch_id", "fragment_count"} for item in prepared.planning_batches()),
            "规划清单不应携带资料正文")
    print("离线分批通过，批次及片段数", prepared.planning_batches())


def main() -> None:
    manifest = json.loads((ROOT / "manifest.json").read_bytes())
    docs = {item["id"]: item for item in manifest["documents"]}
    require(len(docs) == len(manifest["documents"]) == 10, "材料清单缺失或编号重复")
    require(tuple(k for k, d in docs.items() if d["small"]) == SMALL, "小样清单错误")
    originals = json.loads((ROOT / "original/manifest_core.json").read_bytes())["documents"]
    for i, entry in enumerate(originals, 1):
        item = docs[f"{i:02d}"]
        require(entry["url"] == item["source_url"] and entry["filed"] == item["filed"],
                "来源地址或申报日期不一致")
    size = sum(check_translation(docs[key]) for key in SMALL)
    check_preparation(size)
    print(f"小样合计 {size} 段，以下辅助材料不纳入小样")
    for key in ("09", "10"):
        require(docs[key]["synthetic"] is True, "缺少合成标记")
        check_translation(docs[key])
    print("仍待取得或校译", [k for k, d in docs.items() if not d["chinese"]])


if __name__ == "__main__":
    main()
