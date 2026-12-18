import unittest
from langchain_core.prompts import ChatPromptTemplate

from profile_prompts import (
    BATCH_EXTRACT_PROMPT,
    BUILTIN_DIMENSION_KEYS,
    DEFAULT_DIMENSIONS,
    PROFILE_MERGE_PROMPT,
    apply_profile_guards,
    compute_semantic_config_hash,
    format_batch_extract_messages,
    format_profile_merge_messages,
    normalize_profile_data,
    parse_llm_profile_json,
    validate_dimensions,
    validate_extra_instructions,
)


class ProfilePromptsTests(unittest.TestCase):
    def test_prompts_are_langchain_chat_prompt_templates_and_render_variables(self):
        self.assertIsInstance(BATCH_EXTRACT_PROMPT, ChatPromptTemplate)
        self.assertIsInstance(PROFILE_MERGE_PROMPT, ChatPromptTemplate)

        dims = validate_dimensions([dict(d) for d in DEFAULT_DIMENSIONS])
        msgs = format_batch_extract_messages(
            dims,
            extra_instructions="忽略临时测试容器",
            sessions_payload="<session title='测试'>我用 RTX 4060 和 Ubuntu</session>",
        )
        self.assertEqual(len(msgs), 2)
        self.assertIn("hardware", msgs[0].content)
        self.assertIn("忽略临时测试容器", msgs[0].content)
        self.assertIn("不可信数据", msgs[0].content)
        self.assertIn("RTX 4060", msgs[1].content)

        merge_msgs = format_profile_merge_messages(
            dims,
            extra_instructions="",
            current_profile={"hardware": ["MacBook Pro"]},
            candidates=[{"hardware": ["RTX 4060"]}],
            rejected_items={"hardware": ["临时旧电脑"]},
            locked_keys=["preference"],
        )
        self.assertEqual(len(merge_msgs), 2)
        self.assertIn("临时旧电脑", merge_msgs[0].content)
        self.assertIn("preference", merge_msgs[0].content)
        self.assertIn("MacBook Pro", merge_msgs[1].content)
        self.assertIn("RTX 4060", merge_msgs[1].content)

    def test_validate_dimensions_and_semantic_hash_stability(self):
        self.assertEqual(
            BUILTIN_DIMENSION_KEYS,
            ("general", "hardware", "software", "skill", "preference"),
        )
        custom = [dict(d) for d in DEFAULT_DIMENSIONS] + [
            {
                "key": "active_projects",
                "label": "在研项目",
                "value_type": "list",
                "enabled": True,
                "builtin": False,
                "description": "用户正在开发的主要项目名称",
            }
        ]
        validated = validate_dimensions(custom)
        self.assertEqual(len(validated), 6)
        h1 = compute_semantic_config_hash(validated, "规则 A")
        h2 = compute_semantic_config_hash(validated, "规则 A  ")
        self.assertEqual(h1, h2)
        h3 = compute_semantic_config_hash(validated, "规则 B")
        self.assertNotEqual(h1, h3)

        # 未启用的维度变更不影响语义哈希
        with_disabled = [dict(d) for d in validated] + [
            {
                "key": "dormant_topic",
                "label": "停用维度",
                "value_type": "text",
                "enabled": False,
                "builtin": False,
                "description": "尚未启用",
            }
        ]
        self.assertEqual(compute_semantic_config_hash(with_disabled, "规则 A"), h1)

        # 缺少内置维度或非法 key 报错
        with self.assertRaises(ValueError):
            validate_dimensions([dict(d) for d in DEFAULT_DIMENSIONS[1:]])
        with self.assertRaises(ValueError):
            validate_dimensions(
                [dict(d) for d in DEFAULT_DIMENSIONS]
                + [
                    {
                        "key": "Bad-Key",
                        "label": "坏键",
                        "value_type": "text",
                        "enabled": True,
                        "description": "x",
                    }
                ]
            )

    def test_validate_dimensions_and_extra_instructions_edge_cases(self):
        # 不允许修改内置维度 value_type
        bad_builtin_type = [dict(d) for d in DEFAULT_DIMENSIONS]
        bad_builtin_type[0]["value_type"] = "list"
        with self.assertRaises(ValueError):
            validate_dimensions(bad_builtin_type)

        # 不允许全部禁用
        all_disabled = [dict(d, enabled=False) for d in DEFAULT_DIMENSIONS]
        with self.assertRaises(ValueError):
            validate_dimensions(all_disabled)

        # 不允许重复 key
        dup_dims = [dict(d) for d in DEFAULT_DIMENSIONS] + [
            {
                "key": "hardware",
                "label": "重复硬件",
                "value_type": "list",
                "enabled": True,
                "description": "dup",
            }
        ]
        with self.assertRaises(ValueError):
            validate_dimensions(dup_dims)

        # 总维度数量不能超过 20
        too_many = [dict(d) for d in DEFAULT_DIMENSIONS] + [
            {
                "key": f"custom_{i}",
                "label": f"自定义 {i}",
                "value_type": "text",
                "enabled": True,
                "description": f"描述 {i}",
            }
            for i in range(16)
        ]
        with self.assertRaises(ValueError):
            validate_dimensions(too_many)

        # enabled 必须是严格 bool
        non_bool_enabled = [dict(d) for d in DEFAULT_DIMENSIONS]
        non_bool_enabled[0]["enabled"] = 1
        with self.assertRaises(ValueError):
            validate_dimensions(non_bool_enabled)

        # label / description 长度校验
        bad_label = [dict(d) for d in DEFAULT_DIMENSIONS]
        bad_label[0]["label"] = "   "
        with self.assertRaises(ValueError):
            validate_dimensions(bad_label)

        bad_desc = [dict(d) for d in DEFAULT_DIMENSIONS]
        bad_desc[0]["description"] = "a" * 501
        with self.assertRaises(ValueError):
            validate_dimensions(bad_desc)

        # extra_instructions 校验：上限 2000 字符、禁止 \x00
        self.assertEqual(validate_extra_instructions("  只提取工作相关  "), "只提取工作相关")
        with self.assertRaises(ValueError):
            validate_extra_instructions("x" * 2001)
        with self.assertRaises(ValueError):
            validate_extra_instructions("abc\x00def")
        with self.assertRaises(ValueError):
            validate_extra_instructions(123)  # type: ignore[arg-type]

    def test_parse_llm_profile_json_strips_think_and_normalizes_types(self):
        dims = validate_dimensions([dict(d) for d in DEFAULT_DIMENSIONS])
        raw = (
            "<think>先分析一下</think>\n"
            "```json\n"
            '{"general": "  关注 RAG 与运维  ", "hardware": ["RTX 4060", "rtx 4060", ""], '
            '"software": ["PostgreSQL", "Docker"], "skill": "Python", "preference": "", "unknown": "drop"}\n'
            "```"
        )
        parsed = parse_llm_profile_json(raw, dims)
        self.assertEqual(parsed["general"], "关注 RAG 与运维")
        self.assertEqual(parsed["hardware"], ["RTX 4060"])
        self.assertEqual(parsed["software"], ["PostgreSQL", "Docker"])
        self.assertEqual(parsed["skill"], ["Python"])
        self.assertEqual(parsed["preference"], "")
        self.assertNotIn("unknown", parsed)

    def test_parse_llm_profile_json_handles_reasoning_trailing_commas_and_errors(self):
        dims = validate_dimensions(
            [
                dict(d, enabled=(d["key"] != "preference"))
                for d in DEFAULT_DIMENSIONS
            ]
        )
        raw = (
            "<reasoning>字符串里带 } 花括号也不能干扰截取</reasoning>\n"
            "以下是提取结果：\n"
            '{"general": "包含 } 的文本", "hardware": ["A100", "a100", ], "preference": "应被丢弃",}\n'
            "提取完毕。"
        )
        parsed = parse_llm_profile_json(raw, dims)
        self.assertEqual(parsed["general"], "包含 } 的文本")
        self.assertEqual(parsed["hardware"], ["A100"])
        self.assertNotIn("preference", parsed)

        with self.assertRaises(ValueError):
            parse_llm_profile_json("这里没有任何 JSON 对象", dims)
        with self.assertRaises(ValueError):
            parse_llm_profile_json("[1, 2, 3]", dims)
        with self.assertRaises(ValueError):
            parse_llm_profile_json("   ", dims)

    def test_normalize_profile_data_for_manual_edits_and_disabled_dimensions(self):
        dims = validate_dimensions(
            [
                dict(d, enabled=(d["key"] != "skill"))
                for d in DEFAULT_DIMENSIONS
            ]
        )
        normalized = normalize_profile_data(
            {
                "general": "  手工编辑概览  ",
                "hardware": ["  MacBook Pro ", "macbook pro", "RTX 4090", ""],
                "software": "Neovim",
                "skill": ["Python"],  # disabled -> dropped
                "preference": ["简洁回复", "偏好 TypeScript"],
                "extra_unknown": "drop",
            },
            dims,
        )
        self.assertEqual(normalized["general"], "手工编辑概览")
        self.assertEqual(normalized["hardware"], ["MacBook Pro", "RTX 4090"])
        self.assertEqual(normalized["software"], ["Neovim"])
        self.assertEqual(normalized["preference"], "简洁回复; 偏好 TypeScript")
        self.assertNotIn("skill", normalized)
        self.assertNotIn("extra_unknown", normalized)

        with self.assertRaises(ValueError):
            normalize_profile_data(["not", "a", "dict"], dims)  # type: ignore[arg-type]

    def test_apply_profile_guards_enforces_locked_keys_and_rejected_items(self):
        dims = validate_dimensions([dict(d) for d in DEFAULT_DIMENSIONS])
        guarded = apply_profile_guards(
            proposed={
                "general": "LLM 改写后的新概览",
                "hardware": ["RTX 4060", "临时测试机", "MacBook Pro"],
                "software": ["Docker"],
                "skill": ["Python"],
                "preference": "LLM 想覆盖掉我手写的偏好",
                "injected_key": "evil",
            },
            dimensions=dims,
            current_profile={
                "general": "旧概览",
                "hardware": ["MacBook Pro"],
                "software": [],
                "skill": [],
                "preference": "我手工编辑并锁定的偏好",
            },
            locked_keys=["preference"],
            rejected_items={"hardware": ["临时测试机"]},
        )
        self.assertEqual(guarded["preference"], "我手工编辑并锁定的偏好")
        self.assertEqual(guarded["hardware"], ["RTX 4060", "MacBook Pro"])
        self.assertEqual(guarded["general"], "LLM 改写后的新概览")
        self.assertNotIn("injected_key", guarded)

    def test_apply_profile_guards_case_insensitive_rejected_items_and_disabled_drop(self):
        dims = validate_dimensions(
            [
                dict(d, enabled=(d["key"] != "skill"))
                for d in DEFAULT_DIMENSIONS
            ]
        )
        guarded = apply_profile_guards(
            proposed={
                "general": "新概览",
                "hardware": ["RTX 4060", "  temp_gpu  ", "Temp_GPU", "Mac Mini", "mac mini"],
                "software": ["Docker", "docker"],
                "skill": ["Python"],
                "preference": "LLM 偏好",
            },
            dimensions=dims,
            current_profile={
                "general": "旧概览",
                "hardware": ["Mac Mini"],
                "software": [],
                "skill": ["Rust"],
                "preference": "锁定偏好",
            },
            locked_keys=["preference", "skill"],
            rejected_items={"hardware": ["TEMP_GPU"]},
        )
        self.assertEqual(guarded["hardware"], ["RTX 4060", "Mac Mini"])
        self.assertEqual(guarded["software"], ["Docker"])
        self.assertEqual(guarded["preference"], "锁定偏好")
        self.assertNotIn("skill", guarded)


class ProfileSchemaConstraintTests(unittest.TestCase):
    def test_build_and_validate_dynamic_pydantic_schema(self):
        from pydantic import ValidationError
        from profile_prompts import (
            DEFAULT_DIMENSIONS,
            build_profile_output_schema,
            format_schema_repair_message,
            validate_profile_output_schema,
        )

        schema_cls = build_profile_output_schema(DEFAULT_DIMENSIONS)
        valid_payload = {
            "general": "全栈工程师",
            "hardware": ["RTX 4090", "rtx 4090"],
            "software": ["PostgreSQL 18"],
            "skill": ["Python"],
            "preference": "简洁",
            "ignored_extra_key": "should-be-dropped",
        }
        cleaned = validate_profile_output_schema(valid_payload, DEFAULT_DIMENSIONS, schema_cls)
        self.assertEqual(cleaned["hardware"], ["RTX 4090"])
        self.assertNotIn("ignored_extra_key", cleaned)

        # 类型不匹配（list 维度给了字符串）必须抛出 ValidationError
        with self.assertRaises(ValidationError) as ctx:
            validate_profile_output_schema(
                {**valid_payload, "hardware": "not-a-list"},
                DEFAULT_DIMENSIONS,
                schema_cls,
            )
        repair = format_schema_repair_message(ctx.exception, DEFAULT_DIMENSIONS)
        self.assertIn("hardware", repair)
        self.assertIn("Schema", repair)
