"""构建受理、资料复用和第一阶段准备的应用入口。"""

import json
import re
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import PurePath
from threading import RLock
from typing import TYPE_CHECKING, Protocol
from uuid import uuid4

from ..domain.materials import (
    BuildError, BuildSelection, BuiltinSample, PreparedDocument, PreparedRun, RunRecord, SourceInput, digest, doc_summary,
)
from ..domain.preparation import (
    DEFAULT_FRAGMENT_CHARS, INPUT_SUFFIXES, prepare_batches, prepare_document,
)

if TYPE_CHECKING:
    from ..infrastructure.append_base import DerivedBase

SourceLookup = Callable[[str], dict[str, SourceInput]]  # 在同一受理事务内读取旧版资料。


class IntakeRepository(Protocol):
    """串行受理和准备资料所需的持久化能力。"""

    def reserve(
        self, run_id: str, version_name: str | None, prepare: Callable[[SourceLookup], PreparedRun],
        *, library_id: str, resume_run_id: str | None = None,
    ) -> tuple[RunRecord, PreparedRun]: ...

    def reserve_append(
        self, version_name: str | None, prepare: Callable[["DerivedBase"], PreparedRun],
        *, library_id: str, base_run_id: str, action_key: str, fingerprint: str,
    ) -> tuple[RunRecord, PreparedRun | None]: ...

    def reserve_withdrawal(
        self, run_id: str, *, library_id: str, base_run_id: str, doc_id: str, action_key: str, fingerprint: str,
        check_manifest: Callable[[PreparedRun], None] | None = None,
    ) -> tuple[RunRecord, PreparedRun | None]: ...

    def derivation(self, run_id: str) -> dict[str, object] | None: ...

    def require_active_library(self, library_id: str) -> None: ...

    def begin(self, run: PreparedRun) -> None: ...

    def terminate_dispatch(self, run_id: str) -> None: ...


@dataclass(frozen=True)
class AcceptedBuild:
    run: RunRecord  # 首次受理时返回的任务摘要，重放使用同一快照。
    is_new: bool  # 是否首次受理，只有首次受理才调度构建。


class ResumePort(Protocol):
    def preview(self, library: str, source: str,
                prepare: Callable[[str, tuple[SourceInput, ...]], PreparedRun]) -> dict[str, object]: ...

    def accept(self, selection: BuildSelection, key: str, fingerprint: str,
               prepare: Callable[[str, tuple[SourceInput, ...]], PreparedRun],
               *, expected_run_id: str | None = None, check_append: Callable[[PreparedRun], None] | None = None,
               ) -> tuple[AcceptedBuild, PreparedRun | None]: ...


class MaterialIntake:
    def __init__(
        self, store: IntakeRepository, samples: dict[str, BuiltinSample], *,
        fragment_chars: int = DEFAULT_FRAGMENT_CHARS, batch_chars: int | None = None,
        check_manifest: Callable[[PreparedRun], None] | None = None, allow_resume: bool = False,
        resolver_resume: ResumePort | None = None,
    ) -> None:
        self._allow_resume = allow_resume  # 只由专用网页装配开启。
        self._resolver_resume = resolver_resume if allow_resume else None
        self.store = store  # 单进程业务存储。
        self._samples = dict(samples)  # 本机装配的公开或模拟案例白名单。
        self._fragment_chars = fragment_chars  # 兼容旧入口以片段参数指定正文软目标。
        self._batch_chars = fragment_chars if batch_chars is None else batch_chars  # 标准化与装批共用的字符软目标。
        self._check_manifest = check_manifest  # 正式入口注入的规划报文预检，仅本地量算，不调用模型。
        self._lock = RLock()  # 保证进程内去重检查与首次受理登记串行。
        self._accepted: dict[str, tuple[str, RunRecord]] = {}  # 本进程已受理动作，按去重键存内容摘要和首次回复。
        self._pending: dict[str, PreparedRun] = {}  # 预检后的待执行任务，受理期最多一个。

    def list_samples(self) -> list[dict[str, object]]:
        return [
            {"sample_id": sample_id, "name": sample.title, "documents": [
                doc_summary(f"d{index:04d}", source) for index, source in enumerate(sample.documents, 1)
            ]}
            for sample_id, sample in self._samples.items()
        ]

    @staticmethod
    def _fingerprint(selection: BuildSelection) -> str:
        fields: dict[str, object] = {
            "library_id": selection.library_id, "resume_run_id": selection.resume_run_id,
            "resume_stage": selection.resume_stage, "preview_digest": selection.preview_digest,
            "sample_id": selection.sample_id, "base_run_id": selection.base_run_id,
            "keep_ids": selection.keep_ids, "version_name": selection.version_name,
            "files": [(item.display_name, digest(item.zh_bytes)) for item in selection.files],
        }
        if selection.operation == "append":
            fields.update(operation="append", allow_same_name=selection.allow_same_name)
        if selection.operation == "withdraw_source":
            fields.update(operation="withdraw_source", doc_id=selection.withdraw_doc_id, confirmed=selection.confirmed)
        # 旧动作的空授权沿用原摘要。新增授权按集合核对，多值字段换序仍是同一动作。
        if selection.extra_rounds:
            fields["extra_rounds"] = sorted(selection.extra_rounds)
        return digest(json.dumps(fields, ensure_ascii=False).encode("utf-8"))

    def _select(self, lookup: SourceLookup, selection: BuildSelection) -> tuple[SourceInput, ...]:
        sample_id, base_run_id, keep = selection.sample_id, selection.base_run_id, selection.keep_ids
        files = selection.files
        if (selection.version_name is not None and not selection.version_name.strip()
                or sample_id is not None and not sample_id.strip()
                or base_run_id is not None and not base_run_id.strip()):
            raise BuildError(422, "INVALID_INPUT", "名称和编号不能只包含空白。")
        if sample_id is not None:
            if base_run_id is not None or keep is not None or files:
                raise BuildError(422, "INVALID_INPUT", "内置案例不能与旧版或上传资料混用。")
            if sample_id not in self._samples:
                raise BuildError(404, "NOT_FOUND", "内置案例不存在。")
            return self._samples[sample_id].documents
        if any(item.en_bytes is not None or item.original_bytes is not None or item.bilingual is not None
               or item.source_url is not None or item.source_date is not None or item.simulated for item in files):
            raise BuildError(422, "INVALID_INPUT", "上传只接收中文文件，双语资料由本机校译后登记。")
        if base_run_id is None:
            if keep is not None or not files:
                raise BuildError(422, "INVALID_INPUT", "请选择内置案例、上传资料或指定旧版重建。")
            return files
        if keep is None or (not keep and not files) or len(set(keep)) != len(keep) or any(not key.strip() for key in keep):
            raise BuildError(422, "INVALID_INPUT", "请提供无重复的保留清单，合并资料后不得为空。")
        indexed = lookup(base_run_id)
        if set(keep) - indexed.keys():
            raise BuildError(422, "INVALID_INPUT", "保留资料编号不属于所选旧版。")
        return tuple(indexed[key] for key in keep) + files

    def _prepare(self, run_id: str, sources: tuple[SourceInput, ...], *, local: bool = False, first_doc: int = 1) -> PreparedRun:
        documents: list[PreparedDocument] = []
        errors: list[str] = []
        unsupported = False
        for index, source in enumerate(sources, first_doc):
            try:
                documents.append(prepare_document(f"d{index:04d}", source, batch_chars=self._batch_chars))
            except ValueError as error:
                name = source.display_name
                if any(character in name for character in "/\\:\r\n\0") or not name.strip():
                    name = f"第 {index} 份资料"
                if PurePath(source.display_name).suffix.lower() not in INPUT_SUFFIXES:
                    unsupported = True
                errors.append(f"{name}：{error}")
        if errors:
            status, code = (415, "UNSUPPORTED_FILE") if unsupported else (422, "INVALID_INPUT")
            raise BuildError(status, code, "所选资料存在不能导入的文件。", tuple(errors))
        try:
            prepared = prepare_batches(run_id, tuple(documents), fragment_chars=self._fragment_chars,
                                       batch_chars=self._batch_chars)
            if not local and self._check_manifest is not None:
                self._check_manifest(prepared)
            return prepared
        except ValueError as error:
            raise BuildError(422, "INVALID_INPUT", "所选资料无法按预算定位和分批。", (str(error),)) from None

    def _append(self, run_id: str, selection: BuildSelection, base: "DerivedBase") -> PreparedRun:
        from .append_intake import prepare_append

        candidate = prepare_append(
            selection, base, lambda first: self._prepare(run_id, selection.files, local=True, first_doc=first),
        )
        try:
            if self._check_manifest is not None:
                self._check_manifest(candidate)
        except ValueError as error:
            raise BuildError(422, "INVALID_INPUT", "新件无法按预算定位和分批。", (str(error),)) from None
        return candidate

    def _local(self, run_id: str, sources: tuple[SourceInput, ...]) -> PreparedRun:
        return self._prepare(run_id, sources, local=True)

    def preview(self, library: str, source: str) -> dict[str, object]:
        if self._resolver_resume is None or not re.fullmatch(r"r-[0-9a-f]{32}", source):
            raise BuildError(404, "NOT_FOUND", "未开放此续接入口。")
        return self._resolver_resume.preview(library, source, self._local)

    def accept(self, selection: BuildSelection, action_key: str) -> AcceptedBuild:
        if not selection.confirmed:
            raise BuildError(403, "ACCESS_DENIED", "请先确认本批资料可以发送至指定模型渠道。")
        if not action_key.strip():
            raise BuildError(422, "INVALID_INPUT", "构建请求缺少动作去重键。")
        append = selection.operation == "append"
        withdraw = selection.operation == "withdraw_source"
        if (selection.operation not in (None, "append", "withdraw_source")
                or selection.allow_same_name and not append or selection.withdraw_doc_id is not None and not withdraw):
            raise BuildError(422, "INVALID_INPUT", "操作类型或同名确认字段无效。")
        if append and (
            not selection.base_run_id or not selection.base_run_id.strip() or selection.sample_id is not None
            or selection.keep_ids is not None or selection.resume_run_id is not None
            or selection.resume_stage is not None or selection.preview_digest is not None or selection.extra_rounds
            or not selection.files or selection.version_name is not None and not selection.version_name.strip()
        ):
            raise BuildError(422, "INVALID_INPUT", "追加必须指定当前基版和本轮至少一份新原件。")
        if withdraw and (
            not selection.base_run_id or not selection.base_run_id.strip() or not selection.withdraw_doc_id
            or not selection.withdraw_doc_id.strip() or selection.sample_id is not None or selection.files
            or selection.keep_ids is not None or selection.version_name is not None or selection.resume_run_id is not None
            or selection.resume_stage is not None or selection.preview_digest is not None or selection.extra_rounds
        ):
            raise BuildError(422, "INVALID_INPUT", "撤回必须指定当前基版和一份原件编号。")
        resume = selection.resume_run_id
        if resume is not None and (
            not self._allow_resume or not re.fullmatch(r"r-[0-9a-f]{32}", resume) or selection.files or selection.sample_id is not None
            or selection.base_run_id is not None or selection.keep_ids is not None
        ):
            raise BuildError(422, "INVALID_INPUT", "继续提取只能使用专用网页中原任务的完整资料。")
        resolving = selection.resume_stage in ("resolver", "extractor")
        extra_rounds = selection.extra_rounds
        if extra_rounds and (
            any(not isinstance(round_id, str) or not re.fullmatch(r"[a-f0-9]{64}", round_id)
                for round_id in extra_rounds)
            or len(set(extra_rounds)) != len(extra_rounds)
        ):
            raise BuildError(422, "INVALID_INPUT", "待补轮次摘要必须有效且唯一。", ("extra_rounds",))
        if (selection.resume_stage is not None or selection.preview_digest is not None or extra_rounds) and not (
            resolving and resume and self._resolver_resume and selection.version_name is None
            and re.fullmatch(r"[a-f0-9]{64}", selection.preview_digest or "")
        ):
            raise BuildError(422, "INVALID_INPUT", "请在专用网页预览原任务并确认续接阶段。")
        fingerprint = self._fingerprint(selection)
        run_id = f"r-{uuid4().hex}"
        with self._lock:
            prior = self._accepted.get(action_key)
            if prior is not None:
                if prior[0] != fingerprint:
                    raise BuildError(409, "KEY_CONFLICT", "该动作去重键已经用于其他内容。")
                if not resolving:
                    self.store.require_active_library(selection.library_id)
                    return AcceptedBuild(prior[1], False)
            if withdraw:
                assert selection.base_run_id is not None and selection.withdraw_doc_id is not None
                run, prepared = self.store.reserve_withdrawal(
                    run_id, library_id=selection.library_id, base_run_id=selection.base_run_id,
                    doc_id=selection.withdraw_doc_id, action_key=action_key, fingerprint=fingerprint,
                    check_manifest=self._check_manifest,
                )
                self._accepted[action_key] = fingerprint, run
                if prepared is not None:
                    self._pending[run.run_id] = prepared
                return AcceptedBuild(run, prepared is not None)
            if append:
                assert selection.base_run_id is not None
                run, prepared = self.store.reserve_append(
                    selection.version_name, lambda base: self._append(run_id, selection, base),
                    library_id=selection.library_id, base_run_id=selection.base_run_id,
                    action_key=action_key, fingerprint=fingerprint,
                )
                self._accepted[action_key] = (fingerprint, run)
                if prepared is not None:
                    self._pending[run.run_id] = prepared
                return AcceptedBuild(run, prepared is not None)
            if resolving and self._resolver_resume is not None:
                def checked(target: str, raw: tuple[SourceInput, ...]) -> PreparedRun:
                    candidate = replace(self._local(target, raw), resume_run_id=resume, resume_stage=selection.resume_stage)
                    if self._check_manifest is not None:
                        self._check_manifest(candidate)
                    return candidate

                # 解疑重放也核实持久登记。缓存只能用于比对和返回原快照。
                accepted, restored = self._resolver_resume.accept(
                    selection, action_key, fingerprint, checked,
                    expected_run_id=prior[1].run_id if prior else None, check_append=self._check_manifest,
                )
                if prior:
                    return AcceptedBuild(prior[1], False)
                if restored is not None:
                    self._pending[restored.run_id] = restored
                self._accepted[action_key] = (fingerprint, accepted.run)
                return accepted

            def prepare(lookup: SourceLookup) -> PreparedRun:
                if resume is None:
                    return self._prepare(run_id, self._select(lookup, selection))
                material = tuple(lookup(resume).values())
                return replace(self._prepare(run_id, material), resume_run_id=resume)

            run, prepared = self.store.reserve(
                run_id, selection.version_name, prepare, library_id=selection.library_id,
                **({"resume_run_id": resume} if resume is not None else {}),
            )
            self._accepted[action_key] = (fingerprint, run)
            self._pending[run_id] = prepared
        return AcceptedBuild(run, True)

    def start(self, run_id: str) -> PreparedRun:
        """排队任务进入运行态，持久化标准文本、批次和证据后返回执行输入。"""
        with self._lock:
            run = self._pending.pop(run_id, None)
            if run is None:
                raise BuildError(409, "STATE_CHANGED", "构建未排队或已经开始执行。")
            self.store.begin(run)
        return run

    def discard(self, run_id: str) -> None:
        """任务收尾后释放还未交给执行器的预检输入。"""
        with self._lock:
            self._pending.pop(run_id, None)

    def pending_fragments(self, run_id: str) -> int:
        """读取已预检的正文片段数，用于开始前停止的报告。"""
        with self._lock:
            run = self._pending.get(run_id)
            return 0 if run is None else sum(len(batch.fragments) for batch in run.batches)

    def fail_dispatch(self, run_id: str) -> None:
        """调度入口失败时结束已登记的排队任务。"""
        try:
            self.store.terminate_dispatch(run_id)
        except Exception:
            raise BuildError(500, "STORAGE_ERROR", "无法核实调度失败后的构建状态，请重新读取任务。") from None
        finally:
            self.discard(run_id)
