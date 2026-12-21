"""受限传输档案在内存核对完整字段，再保存业务报文及流式片段。"""

from dataclasses import dataclass, field

from .archive import checked_restricted_text, current_request, record_transport, restricted_value
from .protocol import JsonObject, parse_object, tool_content


@dataclass
class StreamArchive:
    frames: list[str] = field(default_factory=list, repr=False)  # 已收齐的原始 SSE 数据行。
    partial_bytes: int = 0  # 不足以判断安全性的尾段字节数，不保存原值。

    def commit(self, *, complete: bool) -> None:
        """先检查跨片内容和参数，同一字段的相邻片段不得逐片入盘。"""
        parsed: list[JsonObject | None] = []
        pieces: dict[tuple[object, ...], list[tuple[int, JsonObject, str]]] = {}
        aliases: dict[tuple[int, str], set[int]] = {}
        next_index: dict[int, int] = {}
        removed: dict[int, list[str]] = {}

        def exclude(at: int, obj: JsonObject, key: str, path: str) -> None:
            obj.pop(key, None)
            removed.setdefault(at, []).append(path)

        def collect(at: int, obj: JsonObject, key: str, group: tuple[object, ...]) -> None:
            if isinstance(obj.get(key), str):
                pieces.setdefault((*group, key), []).append((at, obj, key))

        for at, raw in enumerate(self.frames):
            try:
                frame = parse_object(raw)
            except (ValueError, RecursionError):
                parsed.append(None)
                continue
            parsed.append(frame)
            choices = frame.get("choices")
            if not isinstance(choices, list):
                continue
            for choice_index, choice in enumerate(choices):
                if not isinstance(choice, dict) or not isinstance(delta := choice.get("delta"), dict):
                    continue
                # 私有增量仅在收流时判断进展。保留帧位置与排除原因，不影响用量表中的数值字段。
                if "reasoning" in delta:
                    exclude(at, delta, "reasoning", f"choices/{choice_index}/delta/reasoning（私有推理）")
                collect(at, delta, "content", (choice_index,))
                tool_calls = delta.get("tool_calls")
                if not isinstance(tool_calls, list):
                    continue
                for tool_position, call in enumerate(tool_calls):
                    if not isinstance(call, dict):
                        continue
                    index = call.get("index")
                    identifier = call.get("id")
                    function = call.get("function")
                    if type(index) is not int and isinstance(identifier, str):
                        matches = aliases.get((choice_index, identifier), set())
                        if len(matches) == 1:
                            index = next(iter(matches))
                        elif not matches and isinstance(function, dict) and function.get("name"):
                            index = next_index.get(choice_index, 0)
                    if type(index) is not int:
                        # 无法归属时保留帧位置和其他已核实字段，工具增量不单独落盘。
                        if isinstance(function, dict):
                            for key in ("name", "arguments"):
                                if key in function:
                                    exclude(at, function, key, f"choices/{choice_index}/tool_calls/{tool_position}/{key}")
                        if identifier is not None:
                            exclude(at, call, "id", f"choices/{choice_index}/tool_calls/{tool_position}/id")
                        continue
                    next_index[choice_index] = max(next_index.get(choice_index, 0), index + 1)
                    if isinstance(identifier, str):
                        aliases.setdefault((choice_index, identifier), set()).add(index)
                    collect(at, call, "id", (choice_index, index))
                    if isinstance(function, dict):
                        for key in ("name", "arguments"):
                            collect(at, function, key, (choice_index, index))

        reconstructed: list[JsonObject] = []
        request = current_request.get()
        for group, intervals in pieces.items():
            combined = "".join(str(obj[key]) for _, obj, key in intervals)
            # 合并结果能识别拆成多段的凭据、编码认证地址和私有字段。
            path = "/".join(str(part) for part in group)
            name = "".join(str(obj[key]) for _, obj, key in pieces.get((*group[:-1], "name"), ()))
            if group[-1] == "arguments" and request is not None and name not in request.tool_names:
                for at, obj, key in intervals:
                    exclude(at, obj, key, path + "（未授予该工具）")
                continue
            safe, excluded = checked_restricted_text(combined)
            if len(intervals) > 1 and excluded:
                for at, obj, key in intervals:
                    exclude(at, obj, key, path)
                reconstructed.append({"path": path, "data": safe})
            elif not complete and group[-1] == "arguments":
                try:
                    parse_object(combined)
                except (ValueError, RecursionError):
                    for at, obj, key in intervals:
                        exclude(at, obj, key, path)

        rows: list[JsonObject] = []
        for at, (raw, captured) in enumerate(zip(self.frames, parsed, strict=True), 1):
            exclusions = removed.get(at - 1, [])
            if raw.strip() == "[DONE]":
                rows.append({"position": at, "data": raw})
            elif captured is None:
                rows.append({"position": at, "bytes": len(raw.encode("utf-8")),
                             "excluded": ["无效流式事件，不能可靠判定内容安全"]})
            else:
                fields: list[dict[str, object]] = []
                cleaned = restricted_value(captured, ("frames", at), fields)
                if not exclusions and not fields:
                    rows.append({"position": at, "data": raw})
                else:
                    exclusions.extend(f"{item['path']}（{item['reason']}）" for item in fields)
                    assert isinstance(cleaned, dict)
                    rows.append({"position": at, "data": tool_content(cleaned),
                                 "excluded": list(exclusions)})
        record_transport("网关接收片段", frames=rows, complete=complete, unfinished_bytes=self.partial_bytes,
                         reconstructed=reconstructed)


def record_response_payload(data: bytearray, *, complete: bool) -> None:
    """非流式只保存能按 JSON 和 UTF-8 完整判定的业务正文。"""
    raw: str | None = None
    try:
        if complete and data:
            raw = data.decode("utf-8")
            parse_object(raw.removeprefix("\ufeff"))
    except (ValueError, RecursionError):
        raw = None
    record_transport("网关接收正文", serialized=raw, complete=complete,
               received_bytes=len(data),
               status="已接收正文" if raw is not None else "空正文" if complete and not data else "无法安全解析正文")
