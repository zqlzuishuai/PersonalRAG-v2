"""DSH .zstd 会话流式受限解压、清洗与 Markdown 渲染单元测试。"""

import json
import unittest

import zstandard as zstd

from dsh_parser import (
    DshParseError,
    DshPayloadTooLargeError,
    parse_dsh_zstd,
    render_dsh_markdown,
)


def _compress_jsonl(records: list[dict | str]) -> bytes:
    lines = [
        item if isinstance(item, str) else json.dumps(item, ensure_ascii=False)
        for item in records
    ]
    payload = ("\n".join(lines) + "\n").encode("utf-8")
    return zstd.ZstdCompressor().compress(payload)


class DshParserTests(unittest.TestCase):
    def test_parse_v3_session_filters_noise_cleans_nul_and_extracts_metadata(self):
        records = [
            {
                "type": "session",
                "seq": 1,
                "time": "2026-12-10T10:00:00Z",
                "sessionId": "0eceb300-cd7a-45f5-8cd1-bf43419c949d",
                "workspace": "--home-zjc-PersonalRAG--",
            },
            {
                "type": "turn/start",
                "seq": 2,
                "time": "2026-12-10T10:00:01Z",
                "data": {"turn": 1},
            },
            {
                "type": "request/header",
                "seq": 3,
                "time": "2026-12-10T10:00:01Z",
                "data": {"header": {"config": {"model": "deepseek-chat"}}},
            },
            {
                "type": "user/message",
                "seq": 4,
                "time": "2026-12-10T10:00:02Z",
                "data": {
                    "role": "user",
                    "source": {"kind": "plugin"},
                    "content": [{"type": "text", "text": "运行时系统注入噪音"}],
                },
            },
            {
                "type": "user/message",
                "seq": 5,
                "time": "2026-12-10T10:00:03Z",
                "data": {
                    "role": "user",
                    "source": {"kind": "user"},
                    "content": [{"type": "text", "text": "帮我排查\x00数据库超时\\u0000问题"}],
                },
            },
            {
                "type": "assistant/message",
                "seq": 6,
                "time": "2026-12-10T10:00:05Z",
                "data": {
                    "message": {
                        "role": "assistant",
                        "content": [
                            {"type": "reasoning", "text": "先检查 pg 连接池与网络超时配置"},
                            {"type": "text", "text": "我先读取配置文件确认超时参数。"},
                            {
                                "type": "tool-call",
                                "id": "call_1",
                                "name": "read_file",
                                "arguments": '{"path": "config.py"}',
                            },
                        ],
                    }
                },
            },
            {
                "type": "tool/call",
                "seq": 7,
                "time": "2026-12-10T10:00:05Z",
                "data": {"callId": "call_1", "name": "read_file", "arguments": '{"path": "config.py"}'},
            },
            {
                "type": "tool/result",
                "seq": 8,
                "time": "2026-12-10T10:00:06Z",
                "data": {
                    "message": {
                        "content": [
                            {
                                "toolCallId": "call_1",
                                "isError": False,
                                "content": [{"type": "text", "text": "DB_TIMEOUT=30\x00\nPOOL_SIZE=10"}],
                            }
                        ]
                    }
                },
            },
            {
                "type": "user/message",
                "seq": 9,
                "time": "2026-12-10T10:00:06Z",
                "data": {
                    "role": "user",
                    "source": {"kind": "tool"},
                    "content": [{"type": "text", "text": "重复回填工具输出噪音"}],
                },
            },
            "{bad-json-line",
            {
                "type": "session/title",
                "seq": 10,
                "time": "2026-12-10T10:01:00Z",
                "data": {"title": "排查数据库超时"},
            },
        ]

        parsed = parse_dsh_zstd(_compress_jsonl(records), filename="session.v3.jsonl.zstd")

        self.assertEqual(parsed.title, "排查数据库超时")
        self.assertEqual(
            parsed.source_key,
            "dsh:--home-zjc-PersonalRAG--/session-0eceb300-cd7a-45f5-8cd1-bf43419c949d",
        )
        self.assertEqual(parsed.metadata["provider"], "dsh")
        self.assertEqual(parsed.metadata["model"], "deepseek-chat")
        self.assertEqual(parsed.metadata["source_session_id"], "0eceb300-cd7a-45f5-8cd1-bf43419c949d")
        self.assertEqual(parsed.source_modified_at, "2026-12-10T10:01:00+00:00")
        self.assertEqual(parsed.stats["turn_count"], 1)
        self.assertEqual(parsed.stats["skipped_events"], 1)
        self.assertTrue(parsed.stats["has_reasoning"])
        self.assertTrue(parsed.stats["has_tool_output"])

        # 默认 Markdown 不包含系统噪音、NUL、思考过程与完整工具输出，但包含精简工具摘要
        self.assertNotIn("运行时系统注入噪音", parsed.default_markdown)
        self.assertNotIn("重复回填工具输出噪音", parsed.default_markdown)
        self.assertNotIn("\x00", parsed.default_markdown)
        self.assertNotIn("\\u0000", parsed.default_markdown)
        self.assertIn("帮我排查数据库超时问题", parsed.default_markdown)
        self.assertIn("我先读取配置文件确认超时参数。", parsed.default_markdown)
        self.assertIn("read_file", parsed.default_markdown)
        self.assertNotIn("先检查 pg 连接池与网络超时配置", parsed.default_markdown)
        self.assertNotIn("```text\nDB_TIMEOUT=30", parsed.default_markdown)

        # 开启思考过程与完整工具输出
        with_reasoning = render_dsh_markdown(parsed, include_reasoning=True, include_tool_output=False)
        self.assertIn("先检查 pg 连接池与网络超时配置", with_reasoning)
        self.assertNotIn("```text\nDB_TIMEOUT=30", with_reasoning)

        with_tools = render_dsh_markdown(parsed, include_reasoning=False, include_tool_output=True)
        self.assertNotIn("先检查 pg 连接池与网络超时配置", with_tools)
        self.assertIn("```text\nDB_TIMEOUT=30\nPOOL_SIZE=10\n```", with_tools)

    def test_fallback_title_and_deterministic_source_key_without_session_id(self):
        records = [
            {
                "type": "user/message",
                "seq": 1,
                "data": {
                    "role": "user",
                    "content": [{"type": "text", "text": "如何优化 pgvector 的 HNSW 索引构建速度？\n第二行细节"}],
                },
            },
            {
                "type": "assistant/message",
                "seq": 2,
                "data": {
                    "message": {
                        "role": "assistant",
                        "content": [{"type": "text", "text": "可以调大 maintenance_work_mem。"}],
                    }
                },
            },
        ]
        blob = _compress_jsonl(records)
        first = parse_dsh_zstd(blob, filename="chat_export.zst")
        second = parse_dsh_zstd(blob, filename="chat_export.zst")

        self.assertEqual(first.title, "如何优化 pgvector 的 HNSW 索引构建速度？")
        self.assertTrue(first.source_key.startswith("dsh:upload-"))
        self.assertEqual(first.source_key, second.source_key)
        self.assertFalse(first.stats["has_reasoning"])
        self.assertFalse(first.stats["has_tool_output"])

    def test_rejects_invalid_suffix_corrupted_zstd_and_empty_session(self):
        with self.assertRaises(DshParseError):
            parse_dsh_zstd(b"hello", filename="notes.txt")

        with self.assertRaises(DshParseError):
            parse_dsh_zstd(b"not-a-valid-zstd-frame", filename="broken.zstd")

        empty_session = _compress_jsonl([{"type": "session", "seq": 1}])
        with self.assertRaises(DshParseError):
            parse_dsh_zstd(empty_session, filename="empty.zstd")

    def test_enforces_compressed_and_decompressed_size_limits(self):
        records = [
            {
                "type": "user/message",
                "seq": 1,
                "data": {
                    "role": "user",
                    "content": [{"type": "text", "text": "A" * 4096}],
                },
            }
        ]
        blob = _compress_jsonl(records)

        with self.assertRaises(DshPayloadTooLargeError):
            parse_dsh_zstd(blob, filename="session.zstd", max_compressed_bytes=10)

        with self.assertRaises(DshPayloadTooLargeError):
            parse_dsh_zstd(blob, filename="session.zstd", max_decompressed_bytes=1024)


if __name__ == "__main__":
    unittest.main()
