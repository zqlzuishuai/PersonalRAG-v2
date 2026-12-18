from __future__ import annotations

import html
import re
from dataclasses import dataclass
from functools import lru_cache

import tiktoken
from langchain_text_splitters import MarkdownHeaderTextSplitter, RecursiveCharacterTextSplitter

_FENCE_OPEN_RE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")
_FENCE_CLOSE_RE = re.compile(r"^ {0,3}(`{3,}|~{3,})[ \t]*$")


@dataclass(frozen=True)
class SourceDocInput:
    document_id: str
    version_id: str
    version_no: int
    title: str
    source_type: str
    content: str
    updated_at: str = ""
    provider: str | None = None


@dataclass(frozen=True)
class PackedBatch:
    payload: str
    token_count: int
    document_ids: tuple[str, ...]
    version_ids: tuple[str, ...]
    chunk_index: int = 0
    chunk_total: int = 1


@lru_cache(maxsize=1)
def _get_encoding() -> tiktoken.Encoding:
    return tiktoken.get_encoding("cl100k_base")


def count_tokens(text: str) -> int:
    """Count cl100k_base tokens without failing on special-token literals in user content."""
    if not text:
        return 0
    return len(_get_encoding().encode(text, disallowed_special=()))


def _fold_chars_middle(body_text: str, *, max_chars: int, newline: str) -> str:
    stripped = body_text.rstrip("\r\n")
    trailing_eol = body_text[len(stripped) :]
    if len(stripped) <= 3:
        return body_text
    keep_each = max(1, min(max_chars // 3, (len(stripped) - 1) // 3))
    omitted_chars = len(stripped) - keep_each * 2
    if omitted_chars <= 0:
        return body_text
    return (
        f"{stripped[:keep_each]}"
        f"{newline}... [已折叠 {omitted_chars} 字符] ...{newline}"
        f"{stripped[-keep_each:]}{trailing_eol}"
    )


def _maybe_collapse_fence_body(
    body_lines: list[str],
    *,
    max_chars: int,
    max_lines: int,
    head_lines: int,
    tail_lines: int,
) -> str:
    body_text = "".join(body_lines)
    if len(body_text) <= max_chars and len(body_lines) <= max_lines:
        return body_text

    newline = "\r\n" if "\r\n" in body_text else "\n"
    safe_head = max(0, head_lines)
    safe_tail = max(0, tail_lines)

    if len(body_lines) > safe_head + safe_tail:
        head = [
            _fold_chars_middle(line, max_chars=max_chars, newline=newline)
            if len(line) > max_chars
            else line
            for line in body_lines[:safe_head]
        ]
        tail = (
            [
                _fold_chars_middle(line, max_chars=max_chars, newline=newline)
                if len(line) > max_chars
                else line
                for line in body_lines[-safe_tail:]
            ]
            if safe_tail > 0
            else []
        )
        middle_slice = body_lines[safe_head : len(body_lines) - safe_tail]
        omitted_lines = len(middle_slice)
        omitted_chars = sum(len(line) for line in middle_slice)
        marker = f"... [已折叠 {omitted_lines} 行 / {omitted_chars} 字符] ...{newline}"
        return f"{''.join(head)}{marker}{''.join(tail)}"

    return _fold_chars_middle(body_text, max_chars=max_chars, newline=newline)


def collapse_long_code_blocks(
    text: str,
    *,
    max_chars: int = 2000,
    max_lines: int = 45,
    head_lines: int = 15,
    tail_lines: int = 15,
) -> str:
    """Layer 1 pre-shrinking: fold oversized fenced code blocks while preserving prose and unclosed fences."""
    if not text:
        return text

    lines = text.splitlines(keepends=True)
    out: list[str] = []
    idx = 0
    total_lines = len(lines)

    while idx < total_lines:
        line = lines[idx]
        raw = line.rstrip("\r\n")
        open_match = _FENCE_OPEN_RE.match(raw)
        if not open_match:
            out.append(line)
            idx += 1
            continue

        fence_seq = open_match.group(1)
        fence_char = fence_seq[0]
        fence_len = len(fence_seq)
        info = open_match.group(2)

        # CommonMark rule: backtick fence info strings cannot contain backticks (avoids inline ```foo``` false positives).
        if fence_char == "`" and "`" in info:
            out.append(line)
            idx += 1
            continue

        close_idx: int | None = None
        scan = idx + 1
        while scan < total_lines:
            scan_raw = lines[scan].rstrip("\r\n")
            close_match = _FENCE_CLOSE_RE.match(scan_raw)
            if close_match:
                close_seq = close_match.group(1)
                if close_seq[0] == fence_char and len(close_seq) >= fence_len:
                    close_idx = scan
                    break
            scan += 1

        if close_idx is None:
            # Unclosed fence: preserve remaining lines verbatim without dropping content.
            out.extend(lines[idx:])
            break

        out.append(line)
        body_lines = lines[idx + 1 : close_idx]
        out.append(
            _maybe_collapse_fence_body(
                body_lines,
                max_chars=max_chars,
                max_lines=max_lines,
                head_lines=head_lines,
                tail_lines=tail_lines,
            )
        )
        out.append(lines[close_idx])
        idx = close_idx + 1

    return "".join(out)


def _escape_xml_attr(value: str | None) -> str:
    if not value:
        return ""
    single_line = value.replace("\r\n", " ").replace("\n", " ").replace("\r", " ").replace("\t", " ")
    return html.escape(single_line, quote=True)


def _build_session_open_tag(
    doc: SourceDocInput,
    *,
    max_tag_tokens: int | None = None,
) -> str:
    title = doc.title or ""
    provider = doc.provider or ""
    source_type = doc.source_type or ""
    updated_at = doc.updated_at or ""

    def render(t: str, p: str) -> str:
        return (
            f'<session title="{_escape_xml_attr(t)}" '
            f'source_type="{_escape_xml_attr(source_type)}" '
            f'provider="{_escape_xml_attr(p)}" '
            f'updated_at="{_escape_xml_attr(updated_at)}">'
        )

    tag = render(title, provider)
    if max_tag_tokens is not None and count_tokens(tag) > max_tag_tokens:
        # Clamp long metadata attributes so wrapper never consumes the extraction budget.
        tag = render(title[:120], provider[:40])
        if count_tokens(tag) > max_tag_tokens:
            tag = render(title[:40], provider[:20])
    return tag


def _wrap_session_parts(open_tag: str, body: str, close_tag: str = "</session>") -> str:
    return f"{open_tag}\n{body}\n{close_tag}"


def _split_by_exact_tokens(text: str, max_tokens: int) -> list[str]:
    if not text:
        return [""]
    enc = _get_encoding()
    token_ids = enc.encode(text, disallowed_special=())
    if len(token_ids) <= max_tokens:
        return [text]
    step = max(1, max_tokens)
    pieces: list[str] = []
    for start in range(0, len(token_ids), step):
        chunk_text = enc.decode(token_ids[start : start + step])
        if chunk_text:
            pieces.append(chunk_text)
    return pieces or [text]


def _split_oversized_document(
    doc: SourceDocInput,
    content: str,
    *,
    effective_budget: int,
) -> list[PackedBatch]:
    close_tag = "</session>"
    open_tag = _build_session_open_tag(doc, max_tag_tokens=max(64, effective_budget // 4))
    wrapper_tokens = count_tokens(_wrap_session_parts(open_tag, "", close_tag))
    # Reserve small BPE-boundary cushion so wrapped pieces stay strictly <= effective_budget.
    inner_budget = max(64, effective_budget - wrapper_tokens - 32)

    header_splitter = MarkdownHeaderTextSplitter(
        headers_to_split_on=[("#", "h1"), ("##", "h2"), ("###", "h3")],
        strip_headers=False,
    )
    md_segments = [
        item.page_content
        for item in header_splitter.split_text(content)
        if item.page_content.strip()
    ]
    if not md_segments:
        md_segments = [content]

    char_splitter = RecursiveCharacterTextSplitter.from_tiktoken_encoder(
        encoding_name="cl100k_base",
        chunk_size=inner_budget,
        chunk_overlap=min(200, inner_budget // 10),
        disallowed_special=(),
    )

    refined_segments: list[str] = []
    for seg in md_segments:
        if count_tokens(_wrap_session_parts(open_tag, seg, close_tag)) <= effective_budget:
            refined_segments.append(seg)
            continue

        sub_pieces = char_splitter.split_text(seg)
        if not sub_pieces:
            sub_pieces = [seg]
        for piece in sub_pieces:
            if count_tokens(_wrap_session_parts(open_tag, piece, close_tag)) <= effective_budget:
                refined_segments.append(piece)
            else:
                for tok_piece in _split_by_exact_tokens(piece, inner_budget):
                    # Final safeguard if BPE merge across wrapper newline adds 1-2 tokens.
                    if count_tokens(_wrap_session_parts(open_tag, tok_piece, close_tag)) <= effective_budget:
                        refined_segments.append(tok_piece)
                    else:
                        refined_segments.extend(_split_by_exact_tokens(tok_piece, max(16, inner_budget // 2)))

    # Greedy bin-packing of refined segments into minimal number of batches.
    chunk_payloads: list[str] = []
    current_bin: list[str] = []

    for seg in refined_segments:
        if not current_bin:
            current_bin.append(seg)
            continue
        candidate_body = "\n\n".join([*current_bin, seg])
        candidate_payload = _wrap_session_parts(open_tag, candidate_body, close_tag)
        if count_tokens(candidate_payload) <= effective_budget:
            current_bin.append(seg)
        else:
            chunk_payloads.append(_wrap_session_parts(open_tag, "\n\n".join(current_bin), close_tag))
            current_bin = [seg]

    if current_bin:
        chunk_payloads.append(_wrap_session_parts(open_tag, "\n\n".join(current_bin), close_tag))

    chunk_total = len(chunk_payloads)
    return [
        PackedBatch(
            payload=payload,
            token_count=count_tokens(payload),
            document_ids=(doc.document_id,),
            version_ids=(doc.version_id,),
            chunk_index=idx,
            chunk_total=chunk_total,
        )
        for idx, payload in enumerate(chunk_payloads)
    ]


def pack_documents_for_extraction(
    docs: list[SourceDocInput],
    *,
    max_input_tokens: int = 32000,
    collapse_long_blocks: bool = True,
    prompt_overhead_tokens: int = 2000,
    output_reserve_tokens: int = 2000,
) -> list[PackedBatch]:
    """Three-layer adaptive context packer for profile extraction."""
    if not docs:
        return []

    effective_budget = max(2000, max_input_tokens - prompt_overhead_tokens - output_reserve_tokens)

    batches: list[PackedBatch] = []
    pending_payloads: list[str] = []
    pending_doc_ids: list[str] = []
    pending_ver_ids: list[str] = []

    def flush_pending() -> None:
        if not pending_payloads:
            return
        combined = "\n\n".join(pending_payloads)
        batches.append(
            PackedBatch(
                payload=combined,
                token_count=count_tokens(combined),
                document_ids=tuple(pending_doc_ids),
                version_ids=tuple(pending_ver_ids),
                chunk_index=0,
                chunk_total=1,
            )
        )
        pending_payloads.clear()
        pending_doc_ids.clear()
        pending_ver_ids.clear()

    for doc in docs:
        prepared = collapse_long_code_blocks(doc.content) if collapse_long_blocks else doc.content
        open_tag = _build_session_open_tag(doc)
        wrapped = _wrap_session_parts(open_tag, prepared)

        if count_tokens(wrapped) <= effective_budget:
            if not pending_payloads:
                pending_payloads.append(wrapped)
                pending_doc_ids.append(doc.document_id)
                pending_ver_ids.append(doc.version_id)
            else:
                candidate = "\n\n".join([*pending_payloads, wrapped])
                if count_tokens(candidate) <= effective_budget:
                    pending_payloads.append(wrapped)
                    pending_doc_ids.append(doc.document_id)
                    pending_ver_ids.append(doc.version_id)
                else:
                    flush_pending()
                    pending_payloads.append(wrapped)
                    pending_doc_ids.append(doc.document_id)
                    pending_ver_ids.append(doc.version_id)
        else:
            flush_pending()
            batches.extend(
                _split_oversized_document(
                    doc,
                    prepared,
                    effective_budget=effective_budget,
                )
            )

    flush_pending()
    return batches
