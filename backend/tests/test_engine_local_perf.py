"""纯合成文件的本地计时。以模块运行，不计发布夹具、预热和临时目录清理。"""

import argparse
import cProfile
import json
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from pstats import Stats
from statistics import median
from tempfile import TemporaryDirectory
from time import perf_counter

from backend.tests.release_fixture import prepare_release
from backend.wiki.application.material_intake import MaterialIntake
from backend.wiki.application.reader import ReadingService
from backend.wiki.domain.materials import DEFAULT_LIBRARY_ID, BuildSelection, BuiltinSample, SourceInput, digest
from backend.wiki.infrastructure.knowledge_store import KnowledgeStore
from backend.wiki.infrastructure.material_files import json_bytes
from backend.wiki.infrastructure.version_reader import VersionReader
from backend.wiki.infrastructure.workspace_reader import WorkspaceReader
from backend.wiki.runtime.knowledge_files import CandidateFiles


def measure(operation: Callable[[], object], repeats: int) -> float:
    operation()
    samples = []
    for _ in range(repeats):
        start = perf_counter()
        operation()
        samples.append(perf_counter() - start)
    return round(median(samples) * 1000, 2)


def candidate(root: Path, count: int, commits: int, repeats: int) -> dict[str, float]:
    files = CandidateFiles(root / "candidate")
    files.initialize()
    body = ("合成规则正文、条件和适用范围。\n" * 20).encode()
    current = {Path("entities", f"entry-{number}.md"): body for number in range(count)}
    files.commit({}, current)

    def update() -> None:
        nonlocal current
        for number in range(commits):
            following = current.copy()
            for key in tuple(current)[number % count:][:3]:
                following[key] = body + (b"!\n" if current[key] == body else b"")
            files.commit(current, following)
            current = following

    return {"candidate_commits_ms": measure(update, repeats)}


def published(root: Path, count: int, repeats: int) -> dict[str, float]:
    store = KnowledgeStore(root / "published")
    try:
        source = SourceInput("合成资料.md", "# 合成证据\n\n一个条件。\n".encode())
        intake = MaterialIntake(store, {"sample": BuiltinSample("合成", (source,))})
        run = intake.start(intake.accept(BuildSelection(True, sample_id="sample"), "合成性能").run.run_id)
        directory = store.path(run.run_id)
        proof = prepare_release(directory, run)
        manifest_path = directory / "pages.json"
        manifest = json.loads(manifest_path.read_bytes())
        index = next(page for page in manifest["pages"] if page["page_id"] == "_index")
        files = {}
        cid = run.documents[0].citations[0].cid
        for number in range(count - len(manifest["pages"])):
            name = f"synthetic-{number}"
            path = f"wiki/entities/{name}.md"
            lines = [f"# 合成知识页{number}", *(f"合成证据和适用范围 [{cid}]" for _ in range(20))]
            files[path] = ("\n".join(lines) + "\n").encode()
            manifest["pages"].append({
                "page_id": name, "title": f"合成知识页{number}", "category": "实体", "aliases": [],
                "path": path, "source_doc_id": None, "links": [],
                "evidence": [{"cid": cid, "start": row, "end": row} for row in range(2, len(lines) + 1)],
            })
            index["links"].append(name)
        files[index["path"]] = ("# 索引\n" + "\n".join(f"[[{name}]]" for name in index["links"]) + "\n").encode()
        files["pages.json"] = json_bytes(manifest)
        for name, data in files.items():
            (directory / name).write_bytes(data)
        store.publish(run.run_id, replace(proof, digests={**proof.digests, **{key: digest(v) for key, v in files.items()}}))
        workspace = WorkspaceReader(store)
        reader = ReadingService(VersionReader(store))
        return {
            "catalog_ms": measure(lambda: reader.pages(run.run_id, None), repeats),
            "page_ms": measure(lambda: reader.page(run.run_id, "example"), repeats),
            "overview_ms": measure(lambda: workspace.overview(run.run_id), repeats),
            "empty_chats_ms": measure(lambda: workspace.library_chats(DEFAULT_LIBRARY_ID), repeats),
        }
    finally:
        store.close()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pages", type=int, default=155)
    parser.add_argument("--commits", type=int, default=8)
    parser.add_argument("--repeats", type=int, default=3)
    parser.add_argument("--profile", action="store_true")
    options = parser.parse_args()
    if options.pages < 5 or min(options.commits, options.repeats) < 1:
        parser.error("页数至少为五，提交次数及测量次数为正。")
    with TemporaryDirectory(prefix="wiki-engine-synthetic-") as folder:
        root = Path(folder)
        profiler = cProfile.Profile()
        if options.profile:
            profiler.enable()
        candidate_result = candidate(root, options.pages, options.commits, options.repeats)
        published_result = published(root, options.pages, options.repeats)
        if options.profile:
            profiler.disable()
            Stats(profiler).sort_stats("cumulative").print_stats(20)
    print(json.dumps({**candidate_result, **published_result}, ensure_ascii=False))


if __name__ == "__main__":
    main()
