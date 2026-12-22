"""在基版编号空间登记本轮新增资料。"""

from collections import Counter
from collections.abc import Callable
from dataclasses import replace

from ..domain.materials import BuildError, BuildSelection, PreparedRun
from ..infrastructure.append_base import DerivedBase


def prepare_append(
    selection: BuildSelection, base: DerivedBase, prepare_new: Callable[[int], PreparedRun],
) -> PreparedRun:
    for source in selection.files:
        if (source.en_bytes is not None or source.original_bytes is not None or source.bilingual is not None
                or source.source_url is not None or source.source_date is not None or source.simulated):
            raise BuildError(422, "INVALID_INPUT", "上传只接收中文文件，双语资料由本机校译后登记。")
    added_names = Counter(source.display_name for source in selection.files)
    existing_names = Counter(doc.source.display_name for doc in base.documents)
    conflicts = {name for name, count in added_names.items() if count + existing_names[name] > 1}
    if conflicts and not selection.allow_same_name:
        existing = [f"{doc.source.display_name}（已有 {doc.doc_id}）"
                    for doc in base.documents if doc.source.display_name in conflicts]
        pending = [f"{source.display_name}（新增第 {index} 项）"
                   for index, source in enumerate(selection.files, 1) if source.display_name in conflicts]
        raise BuildError(409, "SAME_NAME_CONFLICT", "请选择是否将所有同名原件按原名分别登记。",
                         tuple(existing + pending))
    candidate = prepare_new(base.next_doc_number)
    last_batch = max(int(batch.batch_id.removeprefix("b")) for batch in base.batches)
    last_part = max(int(part.fragment_id.removeprefix("f")) for batch in base.batches for part in batch.fragments)
    batches = tuple(replace(
        batch, batch_id=f"b{last_batch + index:04d}",
        fragments=tuple(replace(part, fragment_id=f"f{last_part + int(part.fragment_id[1:]):04d}")
                        for part in batch.fragments),
    ) for index, batch in enumerate(candidate.batches, 1))
    return replace(candidate, documents=(*base.documents, *candidate.documents), batches=batches,
                   derived_base=base, inherited_batches=base.batches)
