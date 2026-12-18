"""服务端用户画像编排、增量提取、审校状态机与持久化服务。"""
from __future__ import annotations

from typing import Any
from uuid import UUID

from langchain_core.messages import AIMessage, HumanMessage
from psycopg import Error as PsycopgError
from psycopg.errors import UniqueViolation
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from pydantic import BaseModel, ValidationError

from answering import create_chat_model
from config import Settings
from db import user_transaction
from documents import (
    ALLOWED_SOURCE_TYPES,
    DocumentContentUnavailableError,
    UnsupportedDocumentContentError,
    read_document_version_content,
)
from profile_packing import SourceDocInput, pack_documents_for_extraction
from profile_prompts import (
    apply_profile_guards,
    build_profile_output_schema,
    compute_semantic_config_hash,
    format_batch_extract_messages,
    format_profile_merge_messages,
    format_schema_repair_message,
    format_validation_error_summary,
    normalize_profile_data,
    parse_llm_profile_json,
    validate_dimensions,
    validate_extra_instructions,
    validate_profile_output_schema,
)

_MIN_INPUT_TOKENS = 4000
_MAX_INPUT_TOKENS = 128000
_MAX_FILTER_ITEMS = 100
_MAX_PROVIDER_LEN = 100
_MAX_TAG_LEN = 50
_MAX_LIST_LIMIT = 100
_MAX_SCHEMA_VALIDATION_RETRIES = 2

_CONFIG_COLUMNS = (
    "user_id, enabled, source_types, provider_filters, folder_ids, tag_filters, "
    "dimensions, extra_instructions, max_input_tokens, collapse_long_blocks, "
    "created_at, updated_at"
)
_PROFILE_COLUMNS = (
    "user_id, profile_data, locked_keys, rejected_items, revision, "
    "last_extracted_at, created_at, updated_at"
)
_RUN_COLUMNS = (
    "id, user_id, status, config_hash, config_snapshot, model_config, "
    "source_version_ids, source_summaries, extracted_delta, proposed_profile, "
    "error_code, error_summary, started_at, finished_at, reviewed_at, "
    "created_at, updated_at"
)


class ProfileRevisionConflictError(ValueError):
    """正式画像乐观锁版本号冲突。"""


class ProfileExtractionInProgressError(ValueError):
    """同一用户已有正在进行的画像提取任务。"""


class ProfileRunStateError(ValueError):
    """提取任务当前状态不允许执行该审校操作。"""


class ProfileRunNotFoundError(ValueError):
    """提取任务不存在或不属于当前用户。"""


class ProfileExtractionExecutionError(RuntimeError):
    """画像提取模型调用或响应解析失败。"""


class _NoReadableSourceDocumentsError(ValueError):
    """内部标记：选中文档均不可读或为空正文。"""


def _normalize_uuid(value: Any, field_name: str) -> UUID:
    if isinstance(value, UUID):
        return value
    if isinstance(value, str):
        text = value.strip()
        if text:
            try:
                return UUID(text)
            except ValueError as exc:
                raise ValueError(f"{field_name} 必须是有效的 UUID") from exc
    raise ValueError(f"{field_name} 必须是有效的 UUID")


def _validate_int_range(
    value: Any,
    field_name: str,
    *,
    min_value: int,
    max_value: int | None = None,
) -> int:
    if type(value) is not int:
        raise ValueError(f"{field_name} 必须是整数")
    if value < min_value or (max_value is not None and value > max_value):
        if max_value is None:
            raise ValueError(f"{field_name} 必须大于等于 {min_value}")
        raise ValueError(f"{field_name} 必须在 {min_value} 到 {max_value} 之间")
    return value


def _validate_bool(value: Any, field_name: str) -> bool:
    if type(value) is not bool:
        raise ValueError(f"{field_name} 必须是布尔值")
    return value


def _validate_source_types(raw_value: Any) -> list[str]:
    if not isinstance(raw_value, list):
        raise ValueError("source_types 必须是字符串列表")
    cleaned: list[str] = []
    for item in raw_value:
        if not isinstance(item, str):
            raise ValueError("source_types 元素必须是字符串")
        candidate = item.strip()
        if candidate not in ALLOWED_SOURCE_TYPES:
            raise ValueError(f"不支持的 source_type: {candidate}")
        cleaned.append(candidate)
    unique = list(dict.fromkeys(cleaned))
    if not unique:
        raise ValueError("source_types 不能为空")
    return unique


def _validate_string_filter_list(
    raw_value: Any,
    field_name: str,
    *,
    max_item_len: int,
    max_items: int = _MAX_FILTER_ITEMS,
) -> list[str]:
    if not isinstance(raw_value, list):
        raise ValueError(f"{field_name} 必须是字符串列表")
    cleaned: list[str] = []
    for item in raw_value:
        if not isinstance(item, str) or "\x00" in item:
            raise ValueError(f"{field_name} 元素必须是合法字符串")
        stripped = item.strip()
        if not 1 <= len(stripped) <= max_item_len:
            raise ValueError(f"{field_name} 元素长度必须在 1 到 {max_item_len} 之间")
        cleaned.append(stripped)
    unique = list(dict.fromkeys(cleaned))
    if len(unique) > max_items:
        raise ValueError(f"{field_name} 最多包含 {max_items} 项")
    return unique


def _validate_folder_ids(raw_value: Any) -> list[UUID]:
    if not isinstance(raw_value, list):
        raise ValueError("folder_ids 必须是 UUID 列表")
    unique = list(dict.fromkeys(_normalize_uuid(item, "folder_ids[]") for item in raw_value))
    if len(unique) > _MAX_FILTER_ITEMS:
        raise ValueError(f"folder_ids 最多包含 {_MAX_FILTER_ITEMS} 项")
    return unique


def _validate_locked_keys(raw_value: Any, dimensions: list[dict[str, Any]]) -> list[str]:
    if not isinstance(raw_value, list):
        raise ValueError("locked_keys 必须是字符串列表")
    declared_keys = {d["key"] for d in dimensions}
    cleaned: list[str] = []
    for item in raw_value:
        if not isinstance(item, str):
            raise ValueError("locked_keys 元素必须是字符串")
        key = item.strip()
        if not key or key not in declared_keys:
            raise ValueError(f"locked_keys 包含未声明的维度键: {item}")
        cleaned.append(key)
    return list(dict.fromkeys(cleaned))


def _validate_rejected_items(
    raw_value: Any,
    dimensions: list[dict[str, Any]],
) -> dict[str, list[str]]:
    if not isinstance(raw_value, dict):
        raise ValueError("rejected_items 必须是 JSON 对象")
    list_dim_keys = {d["key"] for d in dimensions if d["value_type"] == "list"}
    normalized: dict[str, list[str]] = {}
    for raw_key, raw_items in raw_value.items():
        if not isinstance(raw_key, str) or raw_key not in list_dim_keys:
            raise ValueError(f"rejected_items 仅支持列表类型维度键，非法键: {raw_key}")
        if not isinstance(raw_items, list):
            raise ValueError(f"rejected_items['{raw_key}'] 必须是字符串列表")
        deduped: list[str] = []
        seen_lower: set[str] = set()
        for item in raw_items:
            if not isinstance(item, str) or "\x00" in item:
                raise ValueError(f"rejected_items['{raw_key}'] 元素必须是合法字符串")
            cleaned = item.strip()
            if not cleaned:
                continue
            lowered = cleaned.lower()
            if lowered in seen_lower:
                continue
            seen_lower.add(lowered)
            deduped.append(cleaned)
        if deduped:
            normalized[raw_key] = deduped
    return normalized


def _serialize_config_row(row: dict[str, Any]) -> dict[str, Any]:
    dimensions = validate_dimensions([dict(d) for d in (row["dimensions"] or [])])
    extra_instructions = validate_extra_instructions(row["extra_instructions"] or "")
    return {
        "user_id": row["user_id"],
        "enabled": bool(row["enabled"]),
        "source_types": list(row["source_types"] or ["conversation"]),
        "provider_filters": list(row["provider_filters"] or []),
        "folder_ids": list(row["folder_ids"] or []),
        "tag_filters": list(row["tag_filters"] or []),
        "dimensions": dimensions,
        "extra_instructions": extra_instructions,
        "max_input_tokens": int(row["max_input_tokens"]),
        "collapse_long_blocks": bool(row["collapse_long_blocks"]),
        "config_hash": compute_semantic_config_hash(dimensions, extra_instructions),
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def _serialize_run_row(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": row["id"],
        "user_id": row["user_id"],
        "status": row["status"],
        "config_hash": row["config_hash"],
        "config_snapshot": dict(row["config_snapshot"] or {}),
        "model_config": dict(row["model_config"] or {}),
        "source_version_ids": list(row["source_version_ids"] or []),
        "source_summaries": list(row["source_summaries"] or []),
        "extracted_delta": dict(row["extracted_delta"] or {}),
        "proposed_profile": dict(row["proposed_profile"] or {}),
        "error_code": row["error_code"],
        "error_summary": row["error_summary"],
        "started_at": row["started_at"],
        "finished_at": row["finished_at"],
        "reviewed_at": row["reviewed_at"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def _serialize_memory_profile(
    row: dict[str, Any],
    *,
    pending_source_count: int,
    pending_review_run: dict[str, Any] | None,
) -> dict[str, Any]:
    return {
        "user_id": row["user_id"],
        "profile_data": dict(row["profile_data"] or {}),
        "locked_keys": list(row["locked_keys"] or []),
        "rejected_items": dict(row["rejected_items"] or {}),
        "revision": int(row["revision"]),
        "last_extracted_at": row["last_extracted_at"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "pending_source_count": pending_source_count,
        "pending_review_run": pending_review_run,
    }


def _ensure_and_load_config(
    cur,
    user_id: UUID,
    *,
    for_update: bool = False,
) -> dict[str, Any]:
    cur.execute(
        "INSERT INTO rag.profile_extraction_configs (user_id) VALUES (%s) ON CONFLICT (user_id) DO NOTHING",
        (user_id,),
    )
    lock_suffix = " FOR UPDATE" if for_update else ""
    row = cur.execute(
        f"SELECT {_CONFIG_COLUMNS} FROM rag.profile_extraction_configs WHERE user_id = %s{lock_suffix}",
        (user_id,),
    ).fetchone()
    if row is None:
        raise RuntimeError("读取画像提取配置失败")
    return _serialize_config_row(row)


def _ensure_and_load_memory_profile(
    cur,
    user_id: UUID,
    *,
    for_update: bool = False,
) -> dict[str, Any]:
    cur.execute(
        "INSERT INTO rag.user_memory_profiles (user_id) VALUES (%s) ON CONFLICT (user_id) DO NOTHING",
        (user_id,),
    )
    lock_suffix = " FOR UPDATE" if for_update else ""
    row = cur.execute(
        f"SELECT {_PROFILE_COLUMNS} FROM rag.user_memory_profiles WHERE user_id = %s{lock_suffix}",
        (user_id,),
    ).fetchone()
    if row is None:
        raise RuntimeError("读取用户正式画像失败")
    return row


def _build_candidate_where_clause(
    user_id: UUID,
    cfg: dict[str, Any],
    *,
    document_ids: list[UUID] | None = None,
    force_reextract: bool = False,
) -> tuple[str, dict[str, Any]]:
    params: dict[str, Any] = {
        "user_id": user_id,
        "source_types": cfg["source_types"],
        "config_hash": cfg["config_hash"],
    }
    conditions = [
        "d.user_id = %(user_id)s",
        "d.deleted_at IS NULL",
        "d.latest_version_id IS NOT NULL",
        "d.source_type = ANY(%(source_types)s::text[])",
    ]
    if cfg["provider_filters"]:
        params["provider_filters"] = cfg["provider_filters"]
        conditions.append("d.metadata->>'provider' = ANY(%(provider_filters)s::text[])")
    if cfg["folder_ids"]:
        params["folder_ids"] = cfg["folder_ids"]
        conditions.append("d.folder_id = ANY(%(folder_ids)s::uuid[])")
    if cfg["tag_filters"]:
        params["tag_filters"] = cfg["tag_filters"]
        conditions.append("d.tags @> %(tag_filters)s::text[]")
    if document_ids is not None:
        params["document_ids"] = document_ids
        conditions.append("d.id = ANY(%(document_ids)s::uuid[])")
    if not force_reextract:
        conditions.append(
            """
            NOT EXISTS (
                SELECT 1
                FROM rag.profile_extracted_versions AS ev
                WHERE ev.user_id = d.user_id
                  AND ev.version_id = d.latest_version_id
                  AND ev.config_hash = %(config_hash)s
            )
            """.strip()
        )
    return " AND ".join(conditions), params


def _count_pending_sources(cur, user_id: UUID, cfg: dict[str, Any]) -> int:
    where_sql, params = _build_candidate_where_clause(user_id, cfg)
    row = cur.execute(
        f"SELECT COUNT(*) AS total_count FROM rag.documents AS d WHERE {where_sql}",
        params,
    ).fetchone()
    return int(row["total_count"]) if row else 0


def _expire_profile_runs(cur, user_id: UUID) -> None:
    cur.execute("""
        UPDATE rag.profile_extraction_runs
        SET status = 'failed', finished_at = clock_timestamp(),
            error_code = 'timeout', error_summary = '提取超时，请手动重试'
        WHERE user_id = %s AND status = 'running'
          AND started_at <= clock_timestamp() - interval '30 minutes'
    """, (user_id,))


def _invalidate_drafts(cur, user_id: UUID) -> None:
    # 调用方持有配置行锁。正在生成的草稿也不能在配置恢复原值后重新生效。
    cur.execute("""
        UPDATE rag.profile_extraction_runs
        SET status = CASE WHEN status = 'running' THEN 'failed' ELSE 'discarded' END,
            reviewed_at = CASE WHEN status = 'pending_review' THEN clock_timestamp() END,
            finished_at = COALESCE(finished_at, clock_timestamp()),
            error_code = 'stale_draft', error_summary = '正式画像或提取规则已变更，草稿已失效'
        WHERE user_id = %s AND status IN ('pending_review', 'running')
    """, (user_id,))


def _fetch_pending_review_run(cur, user_id: UUID) -> dict[str, Any] | None:
    row = cur.execute(
        f"""
        SELECT {_RUN_COLUMNS}
        FROM rag.profile_extraction_runs
        WHERE user_id = %s AND status = 'pending_review'
        ORDER BY created_at DESC, id DESC
        LIMIT 1
        """,
        (user_id,),
    ).fetchone()
    return _serialize_run_row(row) if row is not None else None


def _build_memory_profile_response(cur, user_id: UUID, profile_row: dict[str, Any], cfg: dict[str, Any]) -> dict[str, Any]:
    pending_count = _count_pending_sources(cur, user_id, cfg)
    pending_run = _fetch_pending_review_run(cur, user_id)
    return _serialize_memory_profile(
        profile_row,
        pending_source_count=pending_count,
        pending_review_run=pending_run,
    )


def _extract_response_text(response: Any) -> str:
    if isinstance(response, str):
        return response
    content = getattr(response, "content", None)
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict) and isinstance(item.get("text"), str):
                parts.append(item["text"])
        return "\n".join(parts)
    raise TypeError("模型响应缺少可用的文本内容")


def _has_non_empty_profile_values(
    profile_data: dict[str, Any],
    dimensions: list[dict[str, Any]],
) -> bool:
    normalized = normalize_profile_data(profile_data or {}, dimensions)
    for value in normalized.values():
        if isinstance(value, str) and value.strip():
            return True
        if isinstance(value, list) and len(value) > 0:
            return True
    return False


def _combine_batch_candidates(
    candidates: list[dict[str, Any]],
    dimensions: list[dict[str, Any]],
) -> dict[str, str | list[str]]:
    if len(candidates) == 1:
        return normalize_profile_data(candidates[0], dimensions)
    combined: dict[str, Any] = {}
    for d in dimensions:
        if not d.get("enabled", True):
            continue
        key = d["key"]
        if d["value_type"] == "text":
            parts: list[str] = []
            seen: set[str] = set()
            for cand in candidates:
                val = cand.get(key)
                if isinstance(val, str):
                    cleaned = val.strip()
                    if cleaned and cleaned not in seen:
                        seen.add(cleaned)
                        parts.append(cleaned)
            combined[key] = "; ".join(parts)
        else:
            merged_items: list[str] = []
            seen_lower: set[str] = set()
            for cand in candidates:
                raw_list = cand.get(key)
                if isinstance(raw_list, list):
                    for item in raw_list:
                        if isinstance(item, str):
                            cleaned = item.strip()
                            if cleaned and cleaned.lower() not in seen_lower:
                                seen_lower.add(cleaned.lower())
                                merged_items.append(cleaned)
            combined[key] = merged_items
    return normalize_profile_data(combined, dimensions)


def _sanitize_error_summary(exc: BaseException) -> str:
    if isinstance(exc, _NoReadableSourceDocumentsError):
        return "选中文档正文不可读或为空，未能执行画像提取"
    exc_name = type(exc).__name__.lower()
    if isinstance(exc, TimeoutError) or "timeout" in exc_name:
        return "模型请求超时，请稍后重试"
    if isinstance(exc, (ValueError, TypeError)):
        return "模型输出格式解析失败或输入无效，请稍后重试或调整提取规则"
    return "画像提取执行失败，请检查模型配置或稍后重试"


def _build_source_summaries(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    summaries: list[dict[str, Any]] = []
    for row in rows:
        meta = row.get("metadata") if isinstance(row.get("metadata"), dict) else {}
        updated_at = row.get("updated_at")
        summaries.append(
            {
                "document_id": str(row["document_id"]),
                "version_id": str(row["version_id"]),
                "version_no": int(row["version_no"]),
                "title": row["title"],
                "source_type": row["source_type"],
                "provider": meta.get("provider"),
                "updated_at": updated_at.isoformat() if hasattr(updated_at, "isoformat") else updated_at,
            }
        )
    return summaries


def get_profile_config(settings: Settings, user_id: UUID) -> dict:
    """获取用户的画像提取配置；首次访问自动初始化默认 5 维度配置。"""
    normalized_user_id = _normalize_uuid(user_id, "user_id")
    with user_transaction(settings, normalized_user_id) as conn, conn.cursor(row_factory=dict_row) as cur:
        return _ensure_and_load_config(cur, normalized_user_id)


def save_profile_config(settings: Settings, user_id: UUID, payload: dict) -> dict:
    """校验并保存用户的画像提取规则配置。"""
    normalized_user_id = _normalize_uuid(user_id, "user_id")
    if not isinstance(payload, dict):
        raise ValueError("配置请求体必须是 JSON 对象")

    with user_transaction(settings, normalized_user_id) as conn, conn.cursor(row_factory=dict_row) as cur:
        current = _ensure_and_load_config(cur, normalized_user_id, for_update=True)

        enabled = _validate_bool(payload["enabled"], "enabled") if "enabled" in payload else current["enabled"]
        source_types = (
            _validate_source_types(payload["source_types"])
            if "source_types" in payload
            else current["source_types"]
        )
        provider_filters = (
            _validate_string_filter_list(
                payload["provider_filters"],
                "provider_filters",
                max_item_len=_MAX_PROVIDER_LEN,
            )
            if "provider_filters" in payload
            else current["provider_filters"]
        )
        folder_ids = (
            _validate_folder_ids(payload["folder_ids"])
            if "folder_ids" in payload
            else current["folder_ids"]
        )
        tag_filters = (
            _validate_string_filter_list(
                payload["tag_filters"],
                "tag_filters",
                max_item_len=_MAX_TAG_LEN,
            )
            if "tag_filters" in payload
            else current["tag_filters"]
        )
        dimensions = (
            validate_dimensions(payload["dimensions"])
            if "dimensions" in payload
            else current["dimensions"]
        )
        extra_instructions = (
            validate_extra_instructions(payload["extra_instructions"])
            if "extra_instructions" in payload
            else current["extra_instructions"]
        )
        max_input_tokens = (
            _validate_int_range(
                payload["max_input_tokens"],
                "max_input_tokens",
                min_value=_MIN_INPUT_TOKENS,
                max_value=_MAX_INPUT_TOKENS,
            )
            if "max_input_tokens" in payload
            else current["max_input_tokens"]
        )
        collapse_long_blocks = (
            _validate_bool(payload["collapse_long_blocks"], "collapse_long_blocks")
            if "collapse_long_blocks" in payload
            else current["collapse_long_blocks"]
        )

        updated = cur.execute(
            f"""
            UPDATE rag.profile_extraction_configs
            SET enabled = %s,
                source_types = %s::text[],
                provider_filters = %s::text[],
                folder_ids = %s::uuid[],
                tag_filters = %s::text[],
                dimensions = %s,
                extra_instructions = %s,
                max_input_tokens = %s,
                collapse_long_blocks = %s
            WHERE user_id = %s
            RETURNING {_CONFIG_COLUMNS}
            """,
            (
                enabled,
                source_types,
                provider_filters,
                folder_ids,
                tag_filters,
                Jsonb(dimensions),
                extra_instructions,
                max_input_tokens,
                collapse_long_blocks,
                normalized_user_id,
            ),
        ).fetchone()
        if updated is None:
            raise RuntimeError("保存画像提取配置失败")
        saved = _serialize_config_row(updated)
        if any(saved[k] != current[k] for k in saved if k not in {"created_at", "updated_at"}):
            _invalidate_drafts(cur, normalized_user_id)
        return saved


def get_user_memory_profile(settings: Settings, user_id: UUID) -> dict:
    """获取用户的正式画像主档、待提取数量及最新待审校草稿。"""
    normalized_user_id = _normalize_uuid(user_id, "user_id")
    with user_transaction(settings, normalized_user_id) as conn, conn.cursor(row_factory=dict_row) as cur:
        _expire_profile_runs(cur, normalized_user_id)
        cfg = _ensure_and_load_config(cur, normalized_user_id)
        profile_row = _ensure_and_load_memory_profile(cur, normalized_user_id)
        return _build_memory_profile_response(cur, normalized_user_id, profile_row, cfg)


def update_user_memory_profile(
    settings: Settings,
    user_id: UUID,
    *,
    expected_revision: int,
    profile_data: dict,
    locked_keys: list[str] | None = None,
    rejected_items: dict[str, list[str]] | None = None,
) -> dict:
    """使用乐观锁手工更新正式用户画像、锁定维度与黑名单。"""
    normalized_user_id = _normalize_uuid(user_id, "user_id")
    _validate_int_range(expected_revision, "expected_revision", min_value=1)
    if not isinstance(profile_data, dict):
        raise ValueError("profile_data 必须是 JSON 对象")

    with user_transaction(settings, normalized_user_id) as conn, conn.cursor(row_factory=dict_row) as cur:
        cfg = _ensure_and_load_config(cur, normalized_user_id, for_update=True)
        dimensions = cfg["dimensions"]
        profile_row = _ensure_and_load_memory_profile(cur, normalized_user_id, for_update=True)

        if int(profile_row["revision"]) != expected_revision:
            raise ProfileRevisionConflictError("正式画像版本已更新，请刷新后重试")

        normalized_profile = normalize_profile_data(profile_data, dimensions)
        next_locked_keys = (
            _validate_locked_keys(locked_keys, dimensions)
            if locked_keys is not None
            else list(profile_row["locked_keys"] or [])
        )
        next_rejected_items = (
            _validate_rejected_items(rejected_items, dimensions)
            if rejected_items is not None
            else dict(profile_row["rejected_items"] or {})
        )

        updated = cur.execute(
            f"""
            UPDATE rag.user_memory_profiles
            SET profile_data = %s,
                locked_keys = %s::text[],
                rejected_items = %s,
                revision = revision + 1
            WHERE user_id = %s
            RETURNING {_PROFILE_COLUMNS}
            """,
            (
                Jsonb(normalized_profile),
                next_locked_keys,
                Jsonb(next_rejected_items),
                normalized_user_id,
            ),
        ).fetchone()
        if updated is None:
            raise RuntimeError("更新正式用户画像失败")
        _invalidate_drafts(cur, normalized_user_id)
        return _build_memory_profile_response(cur, normalized_user_id, updated, cfg)


def get_published_user_profile(settings: Settings, user_id: UUID) -> dict:
    """仅供 MCP 只读调用：返回已生效的正式画像 profile_data 与 updated_at。"""
    normalized_user_id = _normalize_uuid(user_id, "user_id")
    with user_transaction(settings, normalized_user_id) as conn, conn.cursor(row_factory=dict_row) as cur:
        row = cur.execute(
            "SELECT profile_data, updated_at FROM rag.user_memory_profiles WHERE user_id = %s",
            (normalized_user_id,),
        ).fetchone()
    if row is None:
        return {"profile_data": {}, "updated_at": None}
    return {
        "profile_data": dict(row["profile_data"] or {}),
        "updated_at": row["updated_at"],
    }


def _lock_pending_review_run(cur, user_id: UUID, run_id: UUID) -> dict[str, Any]:
    """锁定并校验提取任务处于 pending_review 状态。"""
    run_row = cur.execute(
        f"""
        SELECT {_RUN_COLUMNS}
        FROM rag.profile_extraction_runs
        WHERE id = %s AND user_id = %s
        FOR UPDATE
        """,
        (run_id, user_id),
    ).fetchone()
    if run_row is None:
        raise ProfileRunNotFoundError("提取记录不存在或不属于当前用户")
    if run_row["status"] != "pending_review":
        raise ProfileRunStateError(f"当前提取记录状态为 {run_row['status']}，仅 pending_review 可操作")
    return run_row


def _mark_run_failed(
    settings: Settings,
    user_id: UUID,
    run_id: UUID,
    exc: BaseException,
) -> str:
    error_code = "ValueError" if isinstance(exc, _NoReadableSourceDocumentsError) else type(exc).__name__
    error_summary = _sanitize_error_summary(exc)
    try:
        with user_transaction(settings, user_id) as conn:
            conn.execute(
                """
                UPDATE rag.profile_extraction_runs
                SET status = 'failed',
                    error_code = %s,
                    error_summary = %s,
                    finished_at = now()
                WHERE id = %s AND user_id = %s AND status = 'running'
                """,
                (error_code, error_summary, run_id, user_id),
            )
    except PsycopgError as recovery_err:
        exc.add_note(f"记录失败状态时出错：{type(recovery_err).__name__}")
    return error_summary


def _claim_extraction_run(
    settings: Settings,
    user_id: UUID,
    *,
    limit: int,
    document_ids: list[UUID] | None,
    force_reextract: bool,
) -> tuple[dict[str, Any], dict[str, Any], list[dict[str, Any]], int, dict[str, Any]] | None:
    """短事务 1：加载配置与正式画像、查询待提取文档，并抢占 running 运行锁；无目标时返回 None。"""
    with user_transaction(settings, user_id) as conn, conn.cursor(row_factory=dict_row) as cur:
        cfg = _ensure_and_load_config(cur, user_id, for_update=True)
        if not cfg["enabled"]:
            raise ProfileRunStateError("画像提取已停用，请先启用提取规则")
        _expire_profile_runs(cur, user_id)
        if _fetch_pending_review_run(cur, user_id):
            raise ProfileRunStateError("请先应用或放弃待审校草稿")
        profile_row = _ensure_and_load_memory_profile(cur, user_id)
        where_sql, query_params = _build_candidate_where_clause(
            user_id,
            cfg,
            document_ids=document_ids,
            force_reextract=force_reextract,
        )
        count_row = cur.execute(
            f"SELECT COUNT(*) AS total_count FROM rag.documents AS d WHERE {where_sql}",
            query_params,
        ).fetchone()
        total_matching = int(count_row["total_count"]) if count_row else 0

        selected_rows = cur.execute(
            f"""
            SELECT d.id AS document_id,
                   d.latest_version_id AS version_id,
                   v.version_no,
                   d.title,
                   d.source_type,
                   d.metadata,
                   d.updated_at,
                   v.source_modified_at
            FROM rag.documents AS d
            JOIN rag.document_versions AS v
              ON v.id = d.latest_version_id
             AND v.user_id = d.user_id
             AND v.document_id = d.id
            WHERE {where_sql}
            ORDER BY d.updated_at DESC, d.id DESC
            LIMIT %(limit)s
            """,
            {**query_params, "limit": limit},
        ).fetchall()

        if not selected_rows:
            return None

        remaining_count = max(0, total_matching - len(selected_rows))
        config_snapshot = {
            "base_profile_revision": int(profile_row["revision"]),
            "enabled": cfg["enabled"],
            "source_types": cfg["source_types"],
            "provider_filters": cfg["provider_filters"],
            "folder_ids": [str(fid) for fid in cfg["folder_ids"]],
            "tag_filters": cfg["tag_filters"],
            "dimensions": cfg["dimensions"],
            "extra_instructions": cfg["extra_instructions"],
            "max_input_tokens": cfg["max_input_tokens"],
            "collapse_long_blocks": cfg["collapse_long_blocks"],
            "force_reextract": force_reextract,
            "limit": limit,
        }
        source_version_ids = [row["version_id"] for row in selected_rows]
        source_summaries = _build_source_summaries(selected_rows)

        try:
            run_row = cur.execute(
                f"""
                INSERT INTO rag.profile_extraction_runs (
                    user_id, status, config_hash, config_snapshot, model_config,
                    source_version_ids, source_summaries, started_at
                ) VALUES (%s, 'running', %s, %s, %s, %s::uuid[], %s, now())
                RETURNING {_RUN_COLUMNS}
                """,
                (
                    user_id,
                    cfg["config_hash"],
                    Jsonb(config_snapshot),
                    Jsonb({}),
                    source_version_ids,
                    Jsonb(source_summaries),
                ),
            ).fetchone()
        except UniqueViolation as exc:
            raise ProfileExtractionInProgressError("当前已有正在进行的画像提取任务，请稍后重试") from exc

        if run_row is None:
            raise RuntimeError("创建画像提取任务记录失败")

    return cfg, profile_row, selected_rows, remaining_count, run_row


def _load_readable_source_docs(
    settings: Settings,
    user_id: UUID,
    selected_rows: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[SourceDocInput]]:
    """读取选中版本的正文并构造 SourceDocInput；跳过不可读、非文本或空白文档。"""
    readable_rows: list[dict[str, Any]] = []
    source_docs: list[SourceDocInput] = []
    for row in selected_rows:
        try:
            content_info = read_document_version_content(
                settings,
                user_id,
                row["document_id"],
                row["version_id"],
            )
        except (DocumentContentUnavailableError, UnsupportedDocumentContentError):
            continue

        if content_info is None:
            continue
        text = content_info.get("content") or ""
        if not text.strip():
            continue

        meta = row.get("metadata") if isinstance(row.get("metadata"), dict) else {}
        updated_at = row.get("updated_at")
        updated_at_str = updated_at.isoformat() if hasattr(updated_at, "isoformat") else str(updated_at or "")
        readable_rows.append(row)
        source_docs.append(
            SourceDocInput(
                document_id=str(row["document_id"]),
                version_id=str(row["version_id"]),
                version_no=int(row["version_no"]),
                title=row["title"],
                source_type=row["source_type"],
                content=text,
                updated_at=updated_at_str,
                provider=meta.get("provider") if isinstance(meta.get("provider"), str) else None,
            )
        )

    if not source_docs:
        raise _NoReadableSourceDocumentsError("所有选中文档的正文均不可读或为空，无法提取用户画像")
    return readable_rows, source_docs


def _build_structured_runner(
    model: Any,
    schema_cls: type[BaseModel],
) -> tuple[Any, bool, str]:
    """优先绑定 LangChain with_structured_output(json_mode + include_raw)，不兼容时优雅降级。"""
    with_structured = getattr(model, "with_structured_output", None)
    if callable(with_structured):
        try:
            return (
                with_structured(schema_cls, method="json_mode", include_raw=True),
                True,
                "json_mode",
            )
        except (TypeError, NotImplementedError, ValueError):
            try:
                return with_structured(schema_cls, include_raw=True), True, "default"
            except (TypeError, NotImplementedError, ValueError):
                pass
    return model, False, "fallback_validate"


def _invoke_with_schema_validation(
    model: Any,
    messages: list[Any],
    dimensions: list[dict[str, Any]],
    schema_cls: type[BaseModel],
    *,
    max_retries: int = _MAX_SCHEMA_VALIDATION_RETRIES,
) -> tuple[dict[str, str | list[str]], bool, str, int]:
    """执行 LangChain Schema 约束调用与自动纠错校验闭环。

    当模型输出违反 Pydantic Schema（非 JSON、缺键、多余未启用键或类型错误）时，
    将具体字段级错误摘要作为反馈追问模型修正，最多重试 max_retries 次。
    """
    runner, schema_constrained, schema_method = _build_structured_runner(model, schema_cls)
    conversation = list(messages)
    retries = 0

    for attempt in range(max_retries + 1):
        raw_resp = runner.invoke(conversation)
        raw_text_for_feedback = ""

        try:
            if (
                schema_constrained
                and isinstance(raw_resp, dict)
                and ("raw" in raw_resp or "parsed" in raw_resp or "parsing_error" in raw_resp)
            ):
                raw_msg = raw_resp.get("raw")
                parsed_obj = raw_resp.get("parsed")
                parsing_err = raw_resp.get("parsing_error")
                if raw_msg is not None:
                    try:
                        raw_text_for_feedback = _extract_response_text(raw_msg)
                    except TypeError:
                        if parsed_obj is None:
                            raise
                if parsing_err is None and parsed_obj is not None:
                    validated = validate_profile_output_schema(parsed_obj, dimensions, schema_cls)
                    return validated, schema_constrained, schema_method, retries
                if raw_text_for_feedback:
                    validated = validate_profile_output_schema(
                        raw_text_for_feedback,
                        dimensions,
                        schema_cls,
                    )
                    return validated, schema_constrained, schema_method, retries
                if isinstance(parsing_err, Exception):
                    raise parsing_err
                raise ValueError("Structured output returned empty parsed payload")

            if isinstance(raw_resp, BaseModel):
                validated = validate_profile_output_schema(raw_resp, dimensions, schema_cls)
                return validated, schema_constrained, schema_method, retries

            raw_text_for_feedback = _extract_response_text(raw_resp)
            validated = validate_profile_output_schema(
                raw_text_for_feedback,
                dimensions,
                schema_cls,
            )
            return validated, schema_constrained, schema_method, retries
        except (ValidationError, ValueError) as exc:
            if attempt >= max_retries:
                raise ValueError(
                    f"模型输出经 {max_retries + 1} 次尝试仍未通过 Schema 校验: "
                    f"{format_validation_error_summary(exc)}"
                ) from exc
            retries += 1
            if raw_text_for_feedback:
                conversation.append(AIMessage(content=raw_text_for_feedback[:2000]))
            conversation.append(
                HumanMessage(content=format_schema_repair_message(exc, dimensions))
            )

    raise ValueError("模型输出未通过 Schema 校验")


def _execute_extraction_pipeline(
    settings: Settings,
    cfg: dict[str, Any],
    profile_row: dict[str, Any],
    source_docs: list[SourceDocInput],
    *,
    chat_model=None,
) -> tuple[dict[str, Any], dict[str, str | list[str]], dict[str, str | list[str]]]:
    """在事务外执行三层打包、Schema 约束提取与校验闭环、条件合并及代码层硬护栏。"""
    batches = pack_documents_for_extraction(
        source_docs,
        max_input_tokens=cfg["max_input_tokens"],
        collapse_long_blocks=cfg["collapse_long_blocks"],
    )
    if not batches:
        raise _NoReadableSourceDocumentsError("打包后的提取批次为空")

    dimensions: list[dict[str, Any]] = cfg["dimensions"]
    schema_cls = build_profile_output_schema(dimensions)
    extra_instructions: str = cfg["extra_instructions"]
    current_profile_data: dict[str, Any] = dict(profile_row["profile_data"] or {})
    locked_keys: list[str] = list(profile_row["locked_keys"] or [])
    rejected_items: dict[str, list[str]] = dict(profile_row["rejected_items"] or {})

    model = chat_model if chat_model is not None else create_chat_model(settings)
    model_name = (
        getattr(model, "model_name", None)
        or getattr(model, "model", None)
        or getattr(settings, "chat_model_name", None)
        or type(model).__name__
    )
    model_config_data: dict[str, Any] = {
        "model": str(model_name),
        "batches": len(batches),
        "total_tokens": sum(batch.token_count for batch in batches),
        "merge_called": False,
        "schema_constrained": False,
        "schema_method": "fallback_validate",
        "validation_retries": 0,
    }

    candidates: list[dict[str, str | list[str]]] = []
    for batch in batches:
        messages = format_batch_extract_messages(dimensions, extra_instructions, batch.payload)
        parsed_candidate, used_schema, schema_method, retry_count = _invoke_with_schema_validation(
            model,
            messages,
            dimensions,
            schema_cls,
        )
        model_config_data["schema_constrained"] = used_schema
        model_config_data["schema_method"] = schema_method
        model_config_data["validation_retries"] += retry_count
        candidates.append(parsed_candidate)

    extracted_delta = _combine_batch_candidates(candidates, dimensions)
    has_existing_profile = _has_non_empty_profile_values(current_profile_data, dimensions)

    if len(candidates) > 1 or has_existing_profile:
        merge_messages = format_profile_merge_messages(
            dimensions,
            extra_instructions,
            current_profile=normalize_profile_data(current_profile_data, dimensions),
            candidates=candidates,
            rejected_items=rejected_items,
            locked_keys=locked_keys,
        )
        merged_raw, used_schema, schema_method, retry_count = _invoke_with_schema_validation(
            model,
            merge_messages,
            dimensions,
            schema_cls,
        )
        model_config_data["merge_called"] = True
        model_config_data["schema_constrained"] = used_schema
        model_config_data["schema_method"] = schema_method
        model_config_data["validation_retries"] += retry_count
    else:
        merged_raw = candidates[0]

    proposed_profile = apply_profile_guards(
        merged_raw,
        dimensions=dimensions,
        current_profile=current_profile_data,
        locked_keys=locked_keys,
        rejected_items=rejected_items,
    )
    return model_config_data, extracted_delta, proposed_profile


def _complete_extraction_run(
    settings: Settings,
    user_id: UUID,
    run_id: UUID,
    *,
    model_config_data: dict[str, Any],
    readable_rows: list[dict[str, Any]],
    extracted_delta: dict[str, str | list[str]],
    proposed_profile: dict[str, str | list[str]],
) -> dict[str, Any]:
    """短事务 2：写回 pending_review 草稿（不修改正式画像与已提取版本表）。"""
    final_source_version_ids = [row["version_id"] for row in readable_rows]
    final_source_summaries = _build_source_summaries(readable_rows)
    with user_transaction(settings, user_id) as conn, conn.cursor(row_factory=dict_row) as cur:
        updated_run = cur.execute(
            f"""
            UPDATE rag.profile_extraction_runs
            SET status = 'pending_review',
                model_config = %s,
                source_version_ids = %s::uuid[],
                source_summaries = %s,
                extracted_delta = %s,
                proposed_profile = %s,
                finished_at = now()
            WHERE id = %s AND user_id = %s AND status = 'running'
              AND started_at > clock_timestamp() - interval '30 minutes'
            RETURNING {_RUN_COLUMNS}
            """,
            (
                Jsonb(model_config_data),
                final_source_version_ids,
                Jsonb(final_source_summaries),
                Jsonb(extracted_delta),
                Jsonb(proposed_profile),
                run_id,
                user_id,
            ),
        ).fetchone()
    if updated_run is None:
        raise ProfileRunStateError("提取已超时或画像规则已变更，请刷新后重试")
    return updated_run


def run_profile_extraction(
    settings: Settings,
    user_id: UUID,
    *,
    limit: int = 20,
    document_ids: list[UUID] | None = None,
    force_reextract: bool = False,
    chat_model=None,
) -> dict:
    """执行一次增量画像提取；短事务扫描与落盘，事务外调用模型并应用代码层硬护栏。"""
    normalized_user_id = _normalize_uuid(user_id, "user_id")
    _validate_int_range(limit, "limit", min_value=1, max_value=_MAX_LIST_LIMIT)
    _validate_bool(force_reextract, "force_reextract")

    normalized_doc_ids: list[UUID] | None = None
    if document_ids is not None:
        if not isinstance(document_ids, list):
            raise ValueError("document_ids 必须是 UUID 列表")
        normalized_doc_ids = list(
            dict.fromkeys(_normalize_uuid(doc_id, "document_ids[]") for doc_id in document_ids)
        )

    claimed = _claim_extraction_run(
        settings,
        normalized_user_id,
        limit=limit,
        document_ids=normalized_doc_ids,
        force_reextract=force_reextract,
    )
    if claimed is None:
        return {
            "status": "noop",
            "scanned_count": 0,
            "remaining_count": 0,
            "run": None,
        }

    cfg, profile_row, selected_rows, remaining_count, run_row = claimed
    run_id: UUID = run_row["id"]

    try:
        readable_rows, source_docs = _load_readable_source_docs(
            settings,
            normalized_user_id,
            selected_rows,
        )
        model_config_data, extracted_delta, proposed_profile = _execute_extraction_pipeline(
            settings,
            cfg,
            profile_row,
            source_docs,
            chat_model=chat_model,
        )
        updated_run = _complete_extraction_run(
            settings,
            normalized_user_id,
            run_id,
            model_config_data=model_config_data,
            readable_rows=readable_rows,
            extracted_delta=extracted_delta,
            proposed_profile=proposed_profile,
        )
    except Exception as exc:
        error_summary = _mark_run_failed(settings, normalized_user_id, run_id, exc)
        if isinstance(exc, (_NoReadableSourceDocumentsError, ProfileRunStateError)):
            raise
        if isinstance(exc, (ValueError, TypeError)):
            raise ProfileExtractionExecutionError(error_summary) from exc
        raise

    return {
        "status": "pending_review",
        "scanned_count": len(readable_rows),
        "remaining_count": remaining_count,
        "run": _serialize_run_row(updated_run),
    }


def list_profile_extractions(
    settings: Settings,
    user_id: UUID,
    *,
    limit: int = 20,
    offset: int = 0,
) -> list[dict]:
    """分页列出当前用户的画像提取运行历史（按创建时间倒序）。"""
    normalized_user_id = _normalize_uuid(user_id, "user_id")
    _validate_int_range(limit, "limit", min_value=1, max_value=_MAX_LIST_LIMIT)
    _validate_int_range(offset, "offset", min_value=0)

    with user_transaction(settings, normalized_user_id) as conn, conn.cursor(row_factory=dict_row) as cur:
        _expire_profile_runs(cur, normalized_user_id)
        rows = cur.execute(
            f"""
            SELECT {_RUN_COLUMNS}
            FROM rag.profile_extraction_runs
            WHERE user_id = %s
            ORDER BY created_at DESC, id DESC
            LIMIT %s OFFSET %s
            """,
            (normalized_user_id, limit, offset),
        ).fetchall()
    return [_serialize_run_row(row) for row in rows]


def get_profile_extraction(settings: Settings, user_id: UUID, run_id: UUID) -> dict:
    """查询单次画像提取运行详情。"""
    normalized_user_id = _normalize_uuid(user_id, "user_id")
    normalized_run_id = _normalize_uuid(run_id, "run_id")

    with user_transaction(settings, normalized_user_id) as conn, conn.cursor(row_factory=dict_row) as cur:
        _expire_profile_runs(cur, normalized_user_id)
        row = cur.execute(
            f"SELECT {_RUN_COLUMNS} FROM rag.profile_extraction_runs WHERE id = %s AND user_id = %s",
            (normalized_run_id, normalized_user_id),
        ).fetchone()
    if row is None:
        raise ProfileRunNotFoundError("提取记录不存在或不属于当前用户")
    return _serialize_run_row(row)


def apply_profile_extraction(
    settings: Settings,
    user_id: UUID,
    run_id: UUID,
    *,
    expected_revision: int,
    profile_data: dict | None = None,
    rejected_items: dict[str, list[str]] | None = None,
) -> dict:
    """审校并应用 pending_review 草稿至正式画像，同时幂等记录已提取版本。"""
    normalized_user_id = _normalize_uuid(user_id, "user_id")
    normalized_run_id = _normalize_uuid(run_id, "run_id")
    _validate_int_range(expected_revision, "expected_revision", min_value=1)
    if profile_data is not None and not isinstance(profile_data, dict):
        raise ValueError("profile_data 必须是 JSON 对象")

    with user_transaction(settings, normalized_user_id) as conn, conn.cursor(row_factory=dict_row) as cur:
        cfg = _ensure_and_load_config(cur, normalized_user_id, for_update=True)
        dimensions = cfg["dimensions"]

        run_row = _lock_pending_review_run(cur, normalized_user_id, normalized_run_id)

        profile_row = _ensure_and_load_memory_profile(cur, normalized_user_id, for_update=True)
        if int(profile_row["revision"]) != expected_revision:
            raise ProfileRevisionConflictError("正式画像版本已更新，请刷新后重试")

        next_rejected_items = (
            _validate_rejected_items(rejected_items, dimensions)
            if rejected_items is not None
            else dict(profile_row["rejected_items"] or {})
        )
        if (not cfg["enabled"] or run_row["config_hash"] != cfg["config_hash"]
                or run_row["config_snapshot"].get("base_profile_revision") != expected_revision):
            raise ProfileRunStateError("草稿基于旧画像或旧配置，请重新提取")
        candidate_profile = (
            profile_data
            if profile_data is not None
            else dict(run_row["proposed_profile"] or {})
        )
        guarded_profile = apply_profile_guards(
            candidate_profile,
            dimensions=dimensions,
            current_profile=dict(profile_row["profile_data"] or {}),
            locked_keys=list(profile_row["locked_keys"] or []),
            rejected_items=next_rejected_items,
        )

        updated_profile = cur.execute(
            f"""
            UPDATE rag.user_memory_profiles
            SET profile_data = %s,
                rejected_items = %s,
                revision = revision + 1,
                last_extracted_at = now()
            WHERE user_id = %s
            RETURNING {_PROFILE_COLUMNS}
            """,
            (
                Jsonb(guarded_profile),
                Jsonb(next_rejected_items),
                normalized_user_id,
            ),
        ).fetchone()
        if updated_profile is None:
            raise RuntimeError("应用正式画像失败")

        updated_run = cur.execute(
            f"""
            UPDATE rag.profile_extraction_runs
            SET status = 'applied',
                reviewed_at = now()
            WHERE id = %s AND user_id = %s AND status = 'pending_review'
            RETURNING {_RUN_COLUMNS}
            """,
            (normalized_run_id, normalized_user_id),
        ).fetchone()
        if updated_run is None:
            raise ProfileRunStateError("提取记录状态已变更，无法应用")

        source_version_ids = list(run_row["source_version_ids"] or [])
        if source_version_ids:
            cur.execute(
                """
                INSERT INTO rag.profile_extracted_versions (
                    user_id, document_id, version_id, config_hash, run_id
                )
                SELECT dv.user_id, dv.document_id, dv.id, %s, %s
                FROM rag.document_versions AS dv
                WHERE dv.user_id = %s
                  AND dv.id = ANY(%s::uuid[])
                ON CONFLICT (user_id, version_id, config_hash) DO NOTHING
                """,
                (
                    run_row["config_hash"],
                    normalized_run_id,
                    normalized_user_id,
                    source_version_ids,
                ),
            )

        profile_dict = _build_memory_profile_response(cur, normalized_user_id, updated_profile, cfg)

    return {
        "status": "applied",
        "run": _serialize_run_row(updated_run),
        "profile": profile_dict,
    }


def discard_profile_extraction(settings: Settings, user_id: UUID, run_id: UUID) -> dict:
    """放弃 pending_review 草稿，不修改正式画像且不记录已提取版本。"""
    normalized_user_id = _normalize_uuid(user_id, "user_id")
    normalized_run_id = _normalize_uuid(run_id, "run_id")

    with user_transaction(settings, normalized_user_id) as conn, conn.cursor(row_factory=dict_row) as cur:
        _lock_pending_review_run(cur, normalized_user_id, normalized_run_id)

        updated_run = cur.execute(
            f"""
            UPDATE rag.profile_extraction_runs
            SET status = 'discarded',
                reviewed_at = now()
            WHERE id = %s AND user_id = %s AND status = 'pending_review'
            RETURNING {_RUN_COLUMNS}
            """,
            (normalized_run_id, normalized_user_id),
        ).fetchone()
        if updated_run is None:
            raise ProfileRunStateError("提取记录状态已变更，无法放弃")

    return {
        "status": "discarded",
        "run": _serialize_run_row(updated_run),
    }
