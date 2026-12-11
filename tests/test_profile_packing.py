import unittest

from profile_packing import (
    PackedBatch,
    SourceDocInput,
    collapse_long_code_blocks,
    count_tokens,
    pack_documents_for_extraction,
)


class ProfilePackingTests(unittest.TestCase):
    def test_layer1_collapses_long_fenced_blocks_preserving_head_tail_and_prose(self):
        long_lines = [f"log line {i}: status ok" for i in range(120)]
        original = (
            "## Turn 1\n"
            "### User\n我在 Ubuntu 24.04 上配 RTX 4060 跑 Docker。\n\n"
            "### Tool Result\n"
            "```bash\n"
            + "\n".join(long_lines)
            + "\n```\n\n"
            "### Assistant\n已定位是驱动版本问题。\n"
        )
        shrunk = collapse_long_code_blocks(original)
        self.assertIn("Ubuntu 24.04", shrunk)
        self.assertIn("已定位是驱动版本问题", shrunk)
        self.assertIn("log line 0: status ok", shrunk)
        self.assertIn("log line 119: status ok", shrunk)
        self.assertIn("已折叠", shrunk)
        self.assertLess(len(shrunk), len(original) * 0.5)
        # 短代码块不折叠
        short_doc = "前文\n```python\nprint(1)\n```\n后文"
        self.assertEqual(collapse_long_code_blocks(short_doc), short_doc)

    def test_layer2_passes_single_doc_intact_and_merges_multiple_short_sessions(self):
        docs = [
            SourceDocInput(
                document_id=f"doc-{i}",
                version_id=f"ver-{i}",
                version_no=1,
                title=f"短会话 {i}",
                source_type="conversation",
                content=f"## Turn 1\n用户使用 Python 和 FastAPI 做第 {i} 个测试。",
                updated_at="2026-12-11T08:00:00Z",
                provider="dsh",
            )
            for i in range(5)
        ]
        batches = pack_documents_for_extraction(docs, max_input_tokens=16000)
        self.assertEqual(len(batches), 1)
        self.assertIsInstance(batches[0], PackedBatch)
        self.assertEqual(len(batches[0].document_ids), 5)
        self.assertEqual(batches[0].version_ids, tuple(f"ver-{i}" for i in range(5)))
        self.assertEqual(batches[0].token_count, count_tokens(batches[0].payload))
        self.assertIn("短会话 0", batches[0].payload)
        self.assertIn("短会话 4", batches[0].payload)

    def test_layer3_splits_oversized_session_by_headers_and_bin_packs_greedily(self):
        turns = []
        for idx in range(1, 13):
            body = f"## Turn {idx}\n### User\n" + (f"讨论第 {idx} 轮 PostgreSQL 索引与 Vue 架构优化。" * 45)
            turns.append(body)
        huge = "# 超长架构讨论\n\n" + "\n\n".join(turns)
        doc = SourceDocInput(
            document_id="doc-big",
            version_id="ver-big",
            version_no=2,
            title="超长架构讨论",
            source_type="conversation",
            content=huge,
        )
        batches = pack_documents_for_extraction(
            [doc],
            max_input_tokens=4500,
            prompt_overhead_tokens=500,
            output_reserve_tokens=500,
        )
        self.assertGreaterEqual(len(batches), 2)
        self.assertLess(len(batches), 12)  # 贪心装箱，不会拆成 12 个碎块
        for idx, batch in enumerate(batches):
            self.assertEqual(batch.chunk_index, idx)
            self.assertEqual(batch.chunk_total, len(batches))
            self.assertEqual(batch.token_count, count_tokens(batch.payload))
            self.assertLessEqual(batch.token_count, 3500)
        combined = "\n".join(b.payload for b in batches)
        self.assertIn("Turn 1", combined)
        self.assertIn("Turn 12", combined)

    def test_layer3_falls_back_to_tiktoken_splitter_for_single_giant_turn(self):
        giant_turn = "## Turn 1\n" + ("单轮超长文本记录 Python 性能分析结论。" * 600)
        doc = SourceDocInput(
            document_id="doc-giant-turn",
            version_id="ver-giant-turn",
            version_no=1,
            title="单轮超长",
            source_type="conversation",
            content=giant_turn,
        )
        batches = pack_documents_for_extraction(
            [doc],
            max_input_tokens=4500,
            prompt_overhead_tokens=500,
            output_reserve_tokens=500,
        )
        self.assertGreaterEqual(len(batches), 2)
        for idx, batch in enumerate(batches):
            self.assertEqual(batch.chunk_index, idx)
            self.assertEqual(batch.chunk_total, len(batches))
            self.assertEqual(batch.token_count, count_tokens(batch.payload))
            self.assertLessEqual(batch.token_count, 3500)

    def test_collapse_can_be_disabled(self):
        long_block = "```txt\n" + "\n".join(f"row {i}" for i in range(100)) + "\n```"
        doc = SourceDocInput(
            document_id="doc-raw",
            version_id="ver-raw",
            version_no=1,
            title="原始块",
            source_type="conversation",
            content=long_block,
        )
        batches = pack_documents_for_extraction([doc], max_input_tokens=16000, collapse_long_blocks=False)
        self.assertEqual(len(batches), 1)
        self.assertNotIn("已折叠", batches[0].payload)
        self.assertIn("row 50", batches[0].payload)

    def test_count_tokens_handles_special_token_literals_safely(self):
        text = "log: <|endoftext|> and <|fim_prefix|> and <|im_start|>user"
        tokens = count_tokens(text)
        self.assertGreater(tokens, 0)
        doc = SourceDocInput(
            document_id="doc-special",
            version_id="ver-special",
            version_no=1,
            title="Special <|endoftext|>",
            source_type="conversation",
            content=text,
        )
        batches = pack_documents_for_extraction([doc], max_input_tokens=16000)
        self.assertEqual(len(batches), 1)
        self.assertIn("<|endoftext|>", batches[0].payload)
        self.assertEqual(batches[0].token_count, count_tokens(batches[0].payload))

        # Also verify Layer 3 splitter handles special-token literals without raising ValueError
        giant_special = ("日志记录 <|endoftext|> 和 <|fim_prefix|> 数据处理。" * 450)
        giant_doc = SourceDocInput(
            document_id="doc-special-big",
            version_id="ver-special-big",
            version_no=1,
            title="Special Big",
            source_type="conversation",
            content=giant_special,
        )
        giant_batches = pack_documents_for_extraction(
            [giant_doc],
            max_input_tokens=4500,
            prompt_overhead_tokens=500,
            output_reserve_tokens=500,
        )
        self.assertGreaterEqual(len(giant_batches), 2)
        for batch in giant_batches:
            self.assertEqual(batch.token_count, count_tokens(batch.payload))
            self.assertLessEqual(batch.token_count, 3500)

    def test_layer1_tilde_fences_longer_fences_and_inline_backticks(self):
        # 1) tilde fence ~~~ should collapse when exceeding thresholds
        tilde_lines = [f"tilde line {i}" for i in range(80)]
        tilde_doc = "intro ```inline``` text\n~~~yaml\n" + "\n".join(tilde_lines) + "\n~~~\noutro"
        shrunk_tilde = collapse_long_code_blocks(tilde_doc)
        self.assertIn("intro ```inline``` text", shrunk_tilde)
        self.assertIn("tilde line 0", shrunk_tilde)
        self.assertIn("tilde line 79", shrunk_tilde)
        self.assertIn("已折叠", shrunk_tilde)
        self.assertNotIn("tilde line 40", shrunk_tilde)

        # 2) 4-backtick outer fence containing 3-backtick inner lines must only close on >=4 backticks
        inner = ["```python", "print('inner')", "```"] + [f"line {i}" for i in range(80)]
        four_fence = "````markdown\n" + "\n".join(inner) + "\n````\nafter"
        shrunk_four = collapse_long_code_blocks(four_fence)
        self.assertIn("```python", shrunk_four)
        self.assertIn("line 79", shrunk_four)
        self.assertIn("已折叠", shrunk_four)
        self.assertIn("after", shrunk_four)

    def test_layer1_preserves_unclosed_fence_without_dropping_lines(self):
        lines = [f"unclosed line {i}" for i in range(80)]
        unclosed = "before\n```bash\n" + "\n".join(lines)
        result = collapse_long_code_blocks(unclosed)
        self.assertEqual(result, unclosed)

    def test_layer1_single_ultra_long_minified_line_folds_cleanly(self):
        minified = "HEAD_" + ("x" * 6000) + "_TAIL"
        doc = f"before\n```json\n{minified}\n```\nafter"
        shrunk = collapse_long_code_blocks(doc, max_chars=2000, max_lines=45, head_lines=15, tail_lines=15)
        self.assertIn("before", shrunk)
        self.assertIn("after", shrunk)
        self.assertIn("HEAD_", shrunk)
        self.assertIn("_TAIL", shrunk)
        self.assertIn("已折叠", shrunk)
        self.assertLess(len(shrunk), 2500)

    def test_empty_docs_whitespace_and_xml_attribute_escaping(self):
        self.assertEqual(pack_documents_for_extraction([]), [])

        docs = [
            SourceDocInput(
                document_id="doc-ws",
                version_id="ver-ws",
                version_no=1,
                title='Title "with" <tags> &\nnewline',
                source_type="conversation",
                content="   \n\t  ",
                updated_at="2026-12-11T08:00:00Z",
                provider='a"b\nc',
            )
        ]
        batches = pack_documents_for_extraction(docs, max_input_tokens=16000)
        self.assertEqual(len(batches), 1)
        payload = batches[0].payload
        self.assertIn("&quot;", payload)
        self.assertIn("&lt;tags&gt;", payload)
        self.assertIn("&amp;", payload)
        # No raw newline inside the opening <session ...> attribute line
        first_line = payload.splitlines()[0]
        self.assertTrue(first_line.startswith("<session "))
        self.assertTrue(first_line.endswith(">"))
        self.assertEqual(batches[0].token_count, count_tokens(payload))

    def test_exact_token_budget_guarantee_for_batched_docs_with_separators(self):
        # Create several medium docs that each fit individually, but together hit tight budget boundaries
        docs = [
            SourceDocInput(
                document_id=f"doc-{i}",
                version_id=f"ver-{i}",
                version_no=1,
                title=f"Session {i}",
                source_type="conversation",
                content=("Python FastAPI Postgres " * 140),
                updated_at="2026-12-11T08:00:00Z",
                provider="dsh",
            )
            for i in range(6)
        ]
        batches = pack_documents_for_extraction(
            docs,
            max_input_tokens=4000,
            prompt_overhead_tokens=1000,
            output_reserve_tokens=1000,
        )
        effective_budget = 2000
        self.assertGreaterEqual(len(batches), 2)
        seen_ids = []
        for batch in batches:
            self.assertEqual(batch.token_count, count_tokens(batch.payload))
            self.assertLessEqual(batch.token_count, effective_budget)
            seen_ids.extend(batch.document_ids)
        self.assertEqual(seen_ids, [f"doc-{i}" for i in range(6)])


if __name__ == "__main__":
    unittest.main()
