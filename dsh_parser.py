"""DSH（DeepSeek History）.zstd 会话流式受限解压、清洗与 Markdown 渲染模块。

兼容 DSH 两代落盘事件流格式：
- v1: session.jsonl.zstd
- v3: session.v3.jsonl.zstd
"""

from __future__ import annotations

import hashlib
import io
import json
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import zstandard as zstd

ALLOWED_DSH_SUFFIXES = (".zstd", ".zst")
MAX_COMPRESSED_BYTES = 20 * 1024 * 1024  # 20 MiB
MAX_DECOMPRESSED_BYTES = 64 * 1024 * 1024  # 64 MiB
MAX_EVENT_LINES = 200_000
TOOL_SUMMARY_MAX_CHARS = 180
_STREAM_CHUNK_BYTES = 64 * 1024


class DshParseError(ValueError):
    """上传的 DSH 会话文件格式无效或无法提取有效对话。"""


class DshPayloadTooLargeError(DshParseError):
    """压缩包或解压后的事件流超过安全体积/行数上限。"""


@dataclass
class DshParseResult:
    source_key: str
    title: str
    source_modified_at: str | None
    metadata: dict[str, Any]
    stats: dict[str, Any]
    turns: list[dict[str, Any]] = field(default_factory=list)
    default_markdown: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "source_key": self.source_key,
            "title": self.title,
            "source_modified_at": self.source_modified_at,
            "metadata": self.metadata,
            "stats": self.stats,
            "turns": self.turns,
            "default_markdown": self.default_markdown,
        }


def _strip_nul(value: Any) -> Any:
    """递归清除真实 NUL 与转义序列 \\u0000，防止 PostgreSQL 写入失败。"""
    if isinstance(value, str):
        return value.replace("\x00", "").replace("\\u0000", "")
    if isinstance(value, dict):
        return {_strip_nul(k): _strip_nul(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_strip_nul(v) for v in value]
    return value


def _sanitize_control_chars(text: str) -> str:
    return "".join(ch for ch in text if ord(ch) >= 32 and ord(ch) != 127)


def _normalize_iso_timestamp(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    raw = value.strip()
    if not raw:
        return None
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _compact_preview(text: str, limit: int = TOOL_SUMMARY_MAX_CHARS) -> str:
    single = " ".join(text.split())
    if len(single) <= limit:
        return single
    return single[:limit].rstrip() + "…"


def _format_tool_call_summary(name: str, arguments: Any) -> str:
    if arguments is None or arguments == "":
        return name
    if isinstance(arguments, str):
        try:
            parsed = json.loads(arguments)
        except Exception:
            return f"{name}({_compact_preview(arguments, 100)})"
    else:
        parsed = arguments
    if isinstance(parsed, dict):
        pairs = []
        for k, v in list(parsed.items())[:4]:
            v_str = v if isinstance(v, str) else json.dumps(v, ensure_ascii=False)
            pairs.append(f"{k}={_compact_preview(str(v_str), 48)}")
        if len(parsed) > 4:
            pairs.append("…")
        return f"{name}({', '.join(pairs)})"
    return f"{name}({_compact_preview(json.dumps(parsed, ensure_ascii=False), 100)})"


def _render_tool_result_blocks(content_blocks: Any) -> tuple[str, str | None, bool]:
    parts: list[str] = []
    tool_call_id: str | None = None
    is_error = False
    if not isinstance(content_blocks, list):
        return "", None, False
    for block in content_blocks:
        if not isinstance(block, dict):
            continue
        tool_call_id = tool_call_id or block.get("toolCallId") or block.get("tool_call_id")
        is_error = is_error or bool(block.get("isError") or block.get("is_error"))
        content = block.get("content")
        if isinstance(content, list):
            for item in content:
                if isinstance(item, dict) and item.get("text") is not None:
                    parts.append(str(item["text"]))
                else:
                    parts.append(json.dumps(item, ensure_ascii=False))
        elif isinstance(content, str):
            parts.append(content)
        elif block.get("text") is not None:
            parts.append(str(block["text"]))
        else:
            parts.append(json.dumps(block, ensure_ascii=False))
    return "\n".join(p for p in parts if p), tool_call_id, is_error


def _iter_zstd_lines(
    raw_bytes: bytes,
    *,
    max_decompressed_bytes: int,
    max_lines: int,
):
    """流式解压 zstd 字节流并按行产出文本，严格限制解压总字节数与行数。"""
    dctx = zstd.ZstdDecompressor()
    total_decompressed = 0
    line_count = 0
    carry = b""

    try:
        with dctx.stream_reader(io.BytesIO(raw_bytes)) as reader:
            while True:
                chunk = reader.read(_STREAM_CHUNK_BYTES)
                if not chunk:
                    break
                total_decompressed += len(chunk)
                if total_decompressed > max_decompressed_bytes:
                    raise DshPayloadTooLargeError(
                        f"解压后的会话内容超过上限（{max_decompressed_bytes // (1024 * 1024)} MiB）"
                    )
                buffer = carry + chunk
                parts = buffer.split(b"\n")
                carry = parts.pop()
                for raw_line in parts:
                    line = raw_line.decode("utf-8", errors="replace").strip()
                    if not line:
                        continue
                    line_count += 1
                    if line_count > max_lines:
                        raise DshPayloadTooLargeError(f"会话事件行数超过上限（{max_lines} 行）")
                    yield line
    except DshPayloadTooLargeError:
        raise
    except zstd.ZstdError as exc:
        raise DshParseError("无法解压 .zstd 文件，文件可能已损坏或不是有效的 Zstandard 压缩流") from exc

    if carry:
        line = carry.decode("utf-8", errors="replace").strip()
        if line:
            line_count += 1
            if line_count > max_lines:
                raise DshPayloadTooLargeError(f"会话事件行数超过上限（{max_lines} 行）")
            yield line


def _extract_user_text(data: dict[str, Any]) -> str:
    content = data.get("content")
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, dict):
                text = item.get("text")
                if isinstance(text, str) and text.strip():
                    parts.append(text.strip())
            elif isinstance(item, str) and item.strip():
                parts.append(item.strip())
        return "\n\n".join(parts)
    return ""


def _build_source_key(
    source_session_id: str | None,
    workspace: str | None,
    turns: list[dict[str, Any]],
) -> str:
    if source_session_id:
        clean_sid = _sanitize_control_chars(source_session_id.strip())
        if clean_sid.startswith("session-"):
            session_part = clean_sid
        else:
            session_part = f"session-{clean_sid}"
        if workspace:
            clean_ws = _sanitize_control_chars(workspace.strip())
            candidate = f"dsh:{clean_ws}/{session_part}"
        else:
            candidate = f"dsh:{session_part}"
        if len(candidate) <= 255:
            return candidate
        # 不猜测旧截断键的归属，避免将不同会话追加到同一文档。
        identity = json.dumps([workspace, session_part], ensure_ascii=False)
        return "dsh:sha256:" + hashlib.sha256(identity.encode("utf-8")).hexdigest()

    canonical = json.dumps(turns, ensure_ascii=False, sort_keys=True)
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]
    return f"dsh:upload-{digest}"


def _derive_title(
    explicit_title: str | None,
    turns: list[dict[str, Any]],
    filename: str,
) -> str:
    if explicit_title:
        cleaned = _sanitize_control_chars(" ".join(explicit_title.split())).strip()
        if cleaned:
            return cleaned[:200]

    for turn_obj in turns:
        for msg in turn_obj.get("messages", []):
            if msg.get("role") == "user" and msg.get("text"):
                first_line = str(msg["text"]).splitlines()[0].strip()
                cleaned = _sanitize_control_chars(first_line)
                if cleaned:
                    return cleaned[:50]

    stem = Path(filename or "dsh-session").name
    for suffix in (".v3.jsonl.zstd", ".jsonl.zstd", ".jsonl.zst", ".zstd", ".zst"):
        if stem.lower().endswith(suffix):
            stem = stem[: -len(suffix)]
            break
    cleaned_stem = _sanitize_control_chars(stem.strip()) or "DSH 会话"
    return cleaned_stem[:200]


def render_dsh_markdown(
    parsed: DshParseResult | dict[str, Any],
    *,
    title: str | None = None,
    include_reasoning: bool = False,
    include_tool_output: bool = False,
) -> str:
    """将清洗后的结构化 DSH 会话渲染为可读 Markdown。"""
    if isinstance(parsed, DshParseResult):
        data = parsed.to_dict()
    else:
        data = parsed

    doc_title = (title or data.get("title") or "DSH 会话").strip()
    meta = data.get("metadata") or {}
    turns = data.get("turns") or []

    header_parts: list[str] = []
    if meta.get("model"):
        header_parts.append(f"模型：`{meta['model']}`")
    header_parts.append(f"轮次：{len(turns)}")
    if data.get("source_modified_at"):
        header_parts.append(f"时间：{data['source_modified_at']}")

    lines: list[str] = [f"# {doc_title}", "", " · ".join(header_parts), ""]

    for turn_obj in turns:
        turn_no = turn_obj.get("turn", 1)
        lines.append(f"## Turn {turn_no}")
        lines.append("")
        for msg in turn_obj.get("messages", []):
            role = msg.get("role")
            if role == "user":
                lines.append("### User")
                lines.append("")
                lines.append(msg.get("text") or "")
                lines.append("")
            elif role == "assistant":
                lines.append("### Assistant")
                lines.append("")
                reasoning = (msg.get("reasoning") or "").strip()
                if include_reasoning and reasoning:
                    lines.append("> **思考过程**")
                    for r_line in reasoning.splitlines():
                        lines.append(f"> {r_line}" if r_line else ">")
                    lines.append("")
                text = (msg.get("text") or "").strip()
                if text:
                    lines.append(text)
                    lines.append("")
                tool_calls = msg.get("tool_calls") or []
                if tool_calls:
                    lines.append("**工具调用：**")
                    for tc in tool_calls:
                        summary = tc.get("summary") or tc.get("name") or "tool"
                        lines.append(f"- `{summary}`")
                    lines.append("")
            elif role == "tool":
                tool_name = msg.get("tool_name") or "tool"
                status = "失败" if msg.get("is_error") else "成功"
                output = (msg.get("output") or "").strip()
                if include_tool_output and output:
                    lines.append(f"**工具输出 `{tool_name}`（{status}）：**")
                    lines.append("```text")
                    lines.append(output)
                    lines.append("```")
                    lines.append("")
                else:
                    summary = msg.get("summary") or f"{status} · {len(output)} 字符"
                    lines.append(f"- 工具结果 `{tool_name}`（{status}）：{summary}")
                    lines.append("")

    return "\n".join(lines).rstrip() + "\n"


def parse_dsh_zstd(
    raw_bytes: bytes,
    *,
    filename: str = "session.jsonl.zstd",
    max_compressed_bytes: int = MAX_COMPRESSED_BYTES,
    max_decompressed_bytes: int = MAX_DECOMPRESSED_BYTES,
    max_lines: int = MAX_EVENT_LINES,
) -> DshParseResult:
    """流式受限解压并清洗单个 DSH `.zstd`/`.zst` 会话文件。"""
    clean_name = (filename or "").strip()
    if not clean_name.lower().endswith(ALLOWED_DSH_SUFFIXES):
        raise DshParseError("仅支持 .zstd 或 .zst 格式的 DSH 会话文件")
    if not raw_bytes:
        raise DshParseError("上传的文件为空")
    if len(raw_bytes) > max_compressed_bytes:
        raise DshPayloadTooLargeError(
            f"压缩文件超过上限（最大 {max_compressed_bytes // (1024 * 1024)} MiB）"
        )

    event_count = 0
    skipped_events = 0
    explicit_title: str | None = None
    model_name: str | None = None
    source_session_id: str | None = None
    workspace: str | None = None
    latest_ts: datetime | None = None

    current_turn = 0
    turns_map: dict[int, list[dict[str, Any]]] = {}
    turn_order: list[int] = []
    tool_name_by_call_id: dict[str, str] = {}
    has_reasoning = False
    has_tool_output = False
    message_count = 0

    def ensure_turn(turn_no: int) -> list[dict[str, Any]]:
        if turn_no not in turns_map:
            turns_map[turn_no] = []
            turn_order.append(turn_no)
        return turns_map[turn_no]

    for line in _iter_zstd_lines(
        raw_bytes,
        max_decompressed_bytes=max_decompressed_bytes,
        max_lines=max_lines,
    ):
        event_count += 1
        try:
            record = _strip_nul(json.loads(line))
            if not isinstance(record, dict):
                skipped_events += 1
                continue
        except Exception:
            skipped_events += 1
            continue

        ts = _normalize_iso_timestamp(record.get("time"))
        if ts is not None and (latest_ts is None or ts > latest_ts):
            latest_ts = ts

        event_type = record.get("type")
        data = record.get("data") if isinstance(record.get("data"), dict) else {}

        try:
            if event_type == "session":
                sid = (
                    record.get("sessionId")
                    or record.get("session_id")
                    or data.get("sessionId")
                    or data.get("session_id")
                )
                if isinstance(sid, str) and sid.strip():
                    source_session_id = sid.strip()
                ws = record.get("workspace") or data.get("workspace") or record.get("cwd") or data.get("cwd")
                if isinstance(ws, str) and ws.strip():
                    workspace = ws.strip()
                created = _normalize_iso_timestamp(record.get("createdAt") or data.get("createdAt"))
                if created is not None and (latest_ts is None or created > latest_ts):
                    latest_ts = created

            elif event_type == "session/title":
                t = data.get("title")
                if isinstance(t, str) and t.strip():
                    explicit_title = t.strip()

            elif event_type == "request/header":
                header = data.get("header") if isinstance(data.get("header"), dict) else {}
                cfg = header.get("config") if isinstance(header.get("config"), dict) else {}
                m = cfg.get("model")
                if isinstance(m, str) and m.strip():
                    model_name = m.strip()

            elif event_type == "turn/start":
                raw_turn = data.get("turn")
                if isinstance(raw_turn, int) and raw_turn > 0:
                    current_turn = raw_turn

            elif event_type == "user/message":
                source = data.get("source") if isinstance(data.get("source"), dict) else {}
                kind = source.get("kind")
                if kind not in (None, "user"):
                    continue
                text = _extract_user_text(data)
                if not text:
                    continue
                if current_turn <= 0:
                    current_turn = (turn_order[-1] + 1) if turn_order else 1
                ensure_turn(current_turn).append({"role": "user", "text": text})
                message_count += 1

            elif event_type == "assistant/message":
                msg = data.get("message") if isinstance(data.get("message"), dict) else {}
                blocks = msg.get("content")
                if not isinstance(blocks, list):
                    continue
                text_parts: list[str] = []
                reasoning_parts: list[str] = []
                tool_calls: list[dict[str, Any]] = []
                for item in blocks:
                    if not isinstance(item, dict):
                        continue
                    btype = item.get("type")
                    if btype == "text" and isinstance(item.get("text"), str) and item["text"].strip():
                        text_parts.append(item["text"].strip())
                    elif btype == "reasoning" and isinstance(item.get("text"), str) and item["text"].strip():
                        reasoning_parts.append(item["text"].strip())
                    elif btype == "tool-call":
                        call_id = item.get("id") or item.get("callId")
                        name = str(item.get("name") or "tool")
                        if isinstance(call_id, str) and call_id:
                            tool_name_by_call_id[call_id] = name
                        tool_calls.append(
                            {
                                "id": call_id,
                                "name": name,
                                "summary": _format_tool_call_summary(name, item.get("arguments")),
                            }
                        )
                text_joined = "\n\n".join(text_parts)
                reasoning_joined = "\n\n".join(reasoning_parts)
                if not text_joined and not reasoning_joined and not tool_calls:
                    continue
                if reasoning_joined:
                    has_reasoning = True
                if current_turn <= 0:
                    current_turn = (turn_order[-1] if turn_order else 1)
                ensure_turn(current_turn).append(
                    {
                        "role": "assistant",
                        "text": text_joined,
                        "reasoning": reasoning_joined,
                        "tool_calls": tool_calls,
                    }
                )
                message_count += 1

            elif event_type == "tool/result":
                msg = data.get("message") if isinstance(data.get("message"), dict) else {}
                output, tool_call_id, is_error = _render_tool_result_blocks(msg.get("content"))
                if not output and not is_error:
                    continue
                has_tool_output = True
                tool_name = tool_name_by_call_id.get(tool_call_id or "", "tool")
                if current_turn <= 0:
                    current_turn = (turn_order[-1] if turn_order else 1)
                preview = _compact_preview(output) if output else ("执行失败" if is_error else "无输出")
                ensure_turn(current_turn).append(
                    {
                        "role": "tool",
                        "tool_call_id": tool_call_id,
                        "tool_name": tool_name,
                        "is_error": is_error,
                        "summary": preview,
                        "output": output,
                    }
                )
                message_count += 1

        except Exception:
            skipped_events += 1
            continue

    turns = [{"turn": turn_no, "messages": turns_map[turn_no]} for turn_no in turn_order if turns_map[turn_no]]
    if not turns:
        raise DshParseError("未在 .zstd 文件中解析到有效的用户或助手对话内容")

    title = _derive_title(explicit_title, turns, clean_name)
    source_key = _build_source_key(source_session_id, workspace, turns)
    source_modified_at = latest_ts.isoformat() if latest_ts is not None else None

    metadata: dict[str, Any] = {
        "provider": "dsh",
        "turn_count": len(turns),
        "event_count": event_count,
        "skipped_events": skipped_events,
        "original_filename": Path(clean_name).name,
    }
    if source_session_id:
        metadata["source_session_id"] = source_session_id
    if workspace:
        metadata["workspace"] = workspace
    if model_name:
        metadata["model"] = model_name

    stats = {
        "turn_count": len(turns),
        "message_count": message_count,
        "event_count": event_count,
        "skipped_events": skipped_events,
        "has_reasoning": has_reasoning,
        "has_tool_output": has_tool_output,
    }

    result = DshParseResult(
        source_key=source_key,
        title=title,
        source_modified_at=source_modified_at,
        metadata=metadata,
        stats=stats,
        turns=turns,
    )
    result.default_markdown = render_dsh_markdown(
        result,
        include_reasoning=False,
        include_tool_output=False,
    )
    return result
