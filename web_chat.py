"""Session identity is supplied by web_app; chat services own all persistence."""
import logging
from uuid import UUID

from psycopg import Error as DatabaseError
from psycopg.errors import UniqueViolation
from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import JSONResponse

from answer_runs import AnswerConflict
from chat_service import ask_question, get_answer_run_result
from conversations import ChatNotFound, create_conversation, list_conversations, list_messages

logger = logging.getLogger(__name__)


def reply(data, status=200):
    return JSONResponse(data, status_code=status, headers={"Cache-Control": "private, no-store"})


def answer_response(row):
    # Never expose provider errors, internal run metadata or model configuration.
    return reply({
        "run_id": str(row["run_id"]),
        "status": row["status"],
        "answer": row.get("answer"),
        "citations": [
            {k: str(v) if isinstance(v, UUID) else v for k, v in item.items()}
            for item in row.get("citations", [])
        ],
    })


async def handle_chat(request: Request, user_id: UUID):
    settings = request.app.state.settings
    params = request.path_params
    try:
        cid = UUID(params["conversation_id"]) if "conversation_id" in params else None
        rid = UUID(params["run_id"]) if "run_id" in params else None
        if request.method == "POST":
            body = await request.json()
            expected = {"query", "client_request_id"} if cid else {"title"}
            if not isinstance(body, dict) or set(body) != expected:
                raise ValueError
            text = body["query" if cid else "title"]
            if not isinstance(text, str) or not text.strip() or len(text) > (4000 if cid else 120) or chr(0) in text:
                raise ValueError
            text = text.strip()
            text.encode("utf-8")
            if cid:
                if not isinstance(body["client_request_id"], str):
                    raise ValueError
                key = UUID(body["client_request_id"])
    except ValueError:
        return reply({"error": "请检查请求编号、标题或问题内容。"}, 400)

    async def call(fn, *args):
        return await run_in_threadpool(fn, settings, user_id, *args)

    try:
        if rid:
            return answer_response(await call(get_answer_run_result, rid))
        if request.method == "POST":
            if cid:
                return answer_response(await call(ask_question, cid, text, key))
            return reply({"conversation_id": str(await call(create_conversation, text))}, 201)
        if cid:
            rows = await call(list_messages, cid)
            return reply({"messages": [
                {**row, "id": str(row["id"]), "run_id": str(row["run_id"]) if row["run_id"] else None}
                for row in rows
            ]})
        rows = await call(list_conversations)
        return reply({"conversations": [
            {"conversation_id": str(row["conversation_id"]), "title": row["title"],
             "updated_at": row["updated_at"].isoformat()} for row in rows
        ]})
    except ChatNotFound:
        return reply({"error": "会话或回答不存在。"}, 404)
    except (AnswerConflict, UniqueViolation):
        return reply({"error": "请求编号已被使用或当前会话仍有问题正在处理。"}, 409)
    except DatabaseError as exc:
        logger.error("Chat database failure: %s", type(exc).__name__)
        return reply({"error": "问答存储暂不可用，请稍后重试。"}, 503)
    except Exception as exc:
        logger.error("Chat service failure: %s", type(exc).__name__)
        return reply({"error": "未能完成问答，请重试以核对本次结果。"}, 502)
