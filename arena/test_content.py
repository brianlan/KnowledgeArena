"""Interface-level unit tests for arena.content and upgraded arena.ai."""

import ast
import io
import json
import os
from pathlib import Path
import wave
from unittest.mock import MagicMock, patch

from django.test import SimpleTestCase, override_settings

from . import ai, content
from .common import Problem


def _sample_wav():
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(16000)
        wav.writeframes(b"\x00\x00" * 1600)
    return buf.getvalue()


POEM_FINAL_FIXTURE = {
    "schema_version": 1,
    "id": "POEM_001",
    "category": "古诗词",
    "title": "示儿",
    "attribution": {"author": "陆游", "period": "宋"},
    "source": {
        "source_image": "raw/poem.heic",
        "source_index": 1,
        "text": "死去元知万事空，\n但悲不见九州同。\n王师北定中原日，\n家祭无忘告乃翁。",
    },
    "translation": {
        "title_translation": "给儿子看。",
        "context_note": "南宋诗人陆游临终绝笔。",
        "full_translation": "我本来就知道死后万事皆空……",
        "units": [
            {
                "id": 1,
                "original": "死去元知万事空，\n但悲不见九州同。",
                "translation": "（我）本来就知道死后万事皆空，只是悲痛没能看见全国统一。",
                "glosses": [
                    {
                        "term": "但",
                        "category": "虚词",
                        "meaning": "只、只是。",
                        "note": "古今异义，古代常作副词“只”，不是现代的“但是”。",
                    },
                    {
                        "term": "九州",
                        "category": "专名典故",
                        "meaning": "古代中国曾分为九个州，这里借指全中国。",
                    },
                ],
            },
            {
                "id": 2,
                "original": "王师北定中原日，\n家祭无忘告乃翁。",
                "translation": "当朝廷军队向北平定中原那一天，家祭时千万别忘了告诉你们的父亲。",
                "glosses": [
                    {
                        "term": "乃翁",
                        "category": "固定词组",
                        "pinyin": "nǎi wēng",
                        "meaning": "你们的父亲。",
                        "note": "“乃”是“你们的”，“翁”指父亲。",
                    }
                ],
            },
        ],
    },
    "comprehension": {
        "structure": [
            {"label": "临终遗恨", "unit_ids": [1], "content": "直言遗恨。"},
            {"label": "殷切嘱托", "unit_ids": [2], "content": "嘱托儿子。"},
        ],
        "key_details": [
            {
                "focus": "“死去元知万事空”和“但悲不见九州同”之间是什么关系？",
                "insight": "是鲜明的反衬关系，突出诗人至死难忘国家统一。",
                "evidence_unit_ids": [1],
                "evidence_quote": "死去元知万事空，但悲不见九州同。",
            }
        ],
        "theme": {
            "core_message": "表达诗人至死不渝、渴望收复失地、国家统一的爱国情怀。",
            "background": "写于诗人临终之际。",
            "evidence_unit_ids": [1, 2],
        },
        "characters": [
            {
                "name": "陆游",
                "traits": ["坚定爱国", "至死不渝"],
                "analysis": "生命最后时刻依然满心牵挂国家统一。",
                "evidence_unit_ids": [1, 2],
            }
        ],
        "takeaways": [
            {
                "principle": "心怀家国。",
                "connection_to_text": "临终嘱托。",
                "real_world_transfer": "珍惜和平。",
            }
        ],
        "misconceptions": [
            {
                "myth": "认为“万事空”表现了诗人消极绝望。",
                "correction": "是以看淡身外事反衬对国家统一的唯一执念。",
                "evidence_unit_ids": [1, 2],
            }
        ],
    },
}


PROSE_FIXTURE = {
    "type": "classical",
    "source_id": "PROSE_001",
    "genre": "文言文",
    "title": "古人谈读书（一）",
    "attribution": {"source": "《论语》"},
    "translation": {
        "units": [
            {
                "id": 1,
                "paragraph": 1,
                "original": "知之为知之，不知为不知，是知也。",
                "translation": "知道就是知道，不知道就是不知道，这才是智慧。",
                "notes": [
                    {
                        "type": "判断句",
                        "explanation": "“是知也”用句尾“也”表示判断。",
                    }
                ],
                "glosses": [
                    {
                        "term": "知",
                        "category": "通假字",
                        "pinyin": "zhì",
                        "meaning": "同“智”，智慧。",
                        "note": "注意句中前四个“知”读 zhī（知道），最后一个“知”通“智”，读 zhì（智慧）。",
                    },
                    {
                        "term": "知",
                        "category": "实词",
                        "pinyin": "zhī",
                        "meaning": "知道。",
                    },
                ],
            },
            {
                "id": 2,
                "paragraph": 2,
                "original": "敏而好学，不耻下问。",
                "translation": "聪敏而且喜爱学习，不以向不如自己的人请教为耻。",
                "glosses": [
                    {"term": "敏", "category": "实词", "meaning": "聪敏。"},
                ],
            },
            {
                "id": 4,
                "paragraph": 4,
                "original": "我非生而知之者，好古，敏以求之者也。",
                "translation": "我不是生来就知道的人，而是喜好古代文化、勤勉求知的人。",
                "glosses": [
                    {"term": "敏", "category": "实词", "meaning": "勤勉。"},
                    {"term": "之", "category": "代词", "meaning": "代指学问和道理。"},
                ],
            },
        ]
    },
    "comprehension": {
        "key_details": [
            {
                "focus": "第 2 句“敏而好学”和第 4 句“敏以求之”里的“敏”意思一样吗？",
                "insight": "不一样。前者指天资聪敏，后者指行动勤勉。",
                "evidence_unit_ids": [2, 4],
            }
        ],
        "theme": {"core_message": "阐明虚心诚实、勤勉求知的学习态度和方法。"},
        "misconceptions": [
            {
                "myth": "把“不耻下问”理解成不要觉得问问题丢脸。",
                "correction": "“下问”特指向地位、学问不如自己的人请教。",
                "evidence_unit_ids": [2],
            }
        ],
    },
}


class ContentStrategyTests(SimpleTestCase):
    def test_content_module_has_no_django_orm_imports(self):
        source = (Path(__file__).resolve().parent / "content.py").read_text(
            encoding="utf-8"
        )
        tree = ast.parse(source)
        imported = []
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported.extend(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                imported.append(node.module)
        for mod in imported:
            self.assertFalse(mod.startswith("django.db"), mod)
            self.assertNotIn("models", mod.split("."))

    def test_classical_poem_final_yaml_inferred_parse_and_plan(self):
        # `type` omitted: inferred as `classical` from `translation` + `comprehension`.
        parsed = content.parse_item(POEM_FINAL_FIXTURE)
        self.assertEqual(parsed.kind, "classical")
        self.assertEqual(parsed.source_id, "POEM_001")
        self.assertEqual(parsed.title, "示儿")
        self.assertEqual(parsed.payload["genre"], "古诗词")
        self.assertEqual(
            parsed.payload["attribution"], {"author": "陆游", "period": "宋"}
        )
        self.assertIn("家祭无忘告乃翁", parsed.text)

        plan = content.plan_targets(parsed)
        self.assertFalse(plan.async_plan)
        by_key = {t.key: t for t in plan.targets}
        expected_keys = {
            "gloss:u1:但",
            "gloss:u1:九州",
            "unit_trans:u1",
            "gloss:u2:乃翁",
            "unit_trans:u2",
            "detail:0",
            "theme",
            "character:0",
            "misconception:0",
        }
        self.assertEqual(set(by_key), expected_keys)
        # structure, takeaways, title_translation, context_note are excluded in v1.
        for excluded in ("structure", "takeaways", "title_translation", "context_note"):
            self.assertFalse(any(excluded in k for k in by_key))

        # Gloss with pinyin & note tests meaning only and surfaces pinyin/note on back.
        naiweng = by_key["gloss:u2:乃翁"]
        self.assertEqual(naiweng.question_format, "cloze")
        self.assertFalse(naiweng.needs_llm)
        self.assertEqual(naiweng.card["format"], "cloze")
        self.assertEqual(naiweng.card["answers"], ["你们的父亲"])
        self.assertIn("《示儿》", naiweng.card["prompt"])
        self.assertEqual(naiweng.card["prompt"].count("___"), 1)
        self.assertIn("nǎi wēng", naiweng.card["explanation"])
        self.assertIn("“乃”是“你们的”", naiweng.card["explanation"])

        # Open Q&A deterministic dimensions have validated cards without blanks.
        for key in ("unit_trans:u1", "detail:0", "theme", "character:0"):
            t = by_key[key]
            self.assertEqual(t.question_format, "open_qa")
            self.assertFalse(t.needs_llm)
            self.assertEqual(t.card["format"], "open_qa")
            self.assertNotIn("___", t.card["prompt"])
            self.assertTrue(t.card["reference"])
        self.assertEqual(by_key["character:0"].card["key_points"], ["坚定爱国", "至死不渝"])

        # Only misconception (and notes when present) requires LLM rendering.
        mis = by_key["misconception:0"]
        self.assertTrue(mis.needs_llm)
        self.assertIsNone(mis.card)
        self.assertEqual(len(mis.spec["evidence_quotes"]), 2)

    def test_classical_prose_handles_polysemy_duplicate_terms_and_positional_clues(self):
        parsed = content.parse_item(PROSE_FIXTURE)
        self.assertEqual(parsed.payload["genre"], "文言文")
        plan = content.plan_targets(parsed)
        by_key = {t.key: t for t in plan.targets}

        # Same term across units gets distinct keys via unit_id.
        self.assertIn("gloss:u2:敏", by_key)
        self.assertIn("gloss:u4:敏", by_key)
        self.assertEqual(by_key["gloss:u2:敏"].card["answers"], ["聪敏"])
        self.assertEqual(by_key["gloss:u4:敏"].card["answers"], ["勤勉"])

        # Same term listed twice in one unit gets #2 suffix cleanly.
        self.assertIn("gloss:u1:知", by_key)
        self.assertIn("gloss:u1:知#2", by_key)
        # Positional clue from note disambiguates repeated "知" without leaking meaning.
        zhi_prompt = by_key["gloss:u1:知"].card["prompt"]
        self.assertIn("最后一个“知”", zhi_prompt)
        self.assertNotIn("智慧", zhi_prompt)
        self.assertIn("zhì", by_key["gloss:u1:知"].card["explanation"])

        # Notes and misconceptions are marked needs_llm=True.
        self.assertTrue(by_key["note:u1:0"].needs_llm)
        self.assertIsNone(by_key["note:u1:0"].card)
        self.assertTrue(by_key["misconception:0"].needs_llm)

    def test_classical_parse_rejects_malformed_payloads(self):
        # Missing source_id
        bad_no_id = {**PROSE_FIXTURE, "source_id": ""}
        with self.assertRaises(Problem):
            content.parse_item(bad_no_id)

        # Invalid genre
        bad_genre = {**PROSE_FIXTURE, "genre": "现代诗"}
        with self.assertRaises(Problem):
            content.parse_item(bad_genre)

        # Empty units
        bad_units = {
            **PROSE_FIXTURE,
            "translation": {"units": []},
        }
        with self.assertRaises(Problem):
            content.parse_item(bad_units)

        # Mismatched source_id between translation & comprehension
        bad_mismatch = {
            "type": "classical",
            "genre": "古诗词",
            "title": "示儿",
            "translation": {
                "source_id": "A1",
                "units": [{"id": 1, "original": "死去元知万事空。", "translation": "x"}],
            },
            "comprehension": {"source_id": "B2"},
        }
        with self.assertRaises(Problem):
            content.parse_item(bad_mismatch)

        # Zero testable targets (unit has original only, empty translation/glosses/notes/comprehension)
        empty_targets = {
            "type": "classical",
            "source_id": "EMPTY_1",
            "genre": "古诗词",
            "title": "空篇",
            "translation": {"units": [{"id": 1, "original": "白日依山尽。"}]},
            "comprehension": {"structure": [{"label": "仅结构", "unit_ids": [1]}]},
        }
        with self.assertRaises(Problem):
            content.parse_item(empty_targets)

    def test_passage_deterministic_sentence_split_and_attribution_variants(self):
        # 4-line poem with {author, period} -> 4 recitation targets + 1 attribution target
        poem = content.parse_item(
            {
                "type": "passage",
                "title": "示儿",
                "text": "死去元知万事空，\n但悲不见九州同。\n王师北定中原日，\n家祭无忘告乃翁。",
                "attribution": {"author": "陆游", "period": "宋"},
            }
        )
        plan = content.plan_targets(poem)
        self.assertFalse(plan.async_plan)
        keys = [t.key for t in plan.targets]
        self.assertEqual(keys, ["line:1", "line:2", "line:3", "line:4", "attribution"])
        for t in plan.targets:
            self.assertFalse(t.needs_llm)
            self.assertIsNotNone(t.card)
            content.validate_card_content("cloze", t.card)

        self.assertEqual(plan.targets[0].card["answers"], ["死去元知万事空"])
        self.assertTrue(plan.targets[0].card["prompt"].startswith("___，\n但悲不见九州同。"))
        attr_card = plan.targets[-1].card
        self.assertEqual(attr_card["answers"], ["宋", "陆游"])
        self.assertEqual(attr_card["prompt"], "《示儿》的作者是___代的___。")

        # Period already ending with 朝 avoids duplicate 代
        tang = content.parse_item(
            {
                "type": "passage",
                "title": "乞巧",
                "text": "七夕今宵看碧霄，\n牵牛织女渡河桥。",
                "attribution": {"author": "林杰", "period": "唐朝"},
            }
        )
        tang_attr = content.plan_targets(tang).targets[-1].card
        self.assertEqual(tang_attr["prompt"], "《乞巧》的作者是___的___。")
        self.assertEqual(tang_attr["answers"], ["唐朝", "林杰"])

        # Source-only attribution -> 1 blank
        analects = content.parse_item(
            {
                "type": "passage",
                "title": "古人谈读书（一）",
                "text": "敏而好学，不耻下问。\n默而识之，学而不厌。",
                "attribution": {"source": "《论语》"},
            }
        )
        analects_attr = content.plan_targets(analects).targets[-1].card
        self.assertEqual(analects_attr["prompt"], "《古人谈读书（一）》出自___。")
        self.assertEqual(analects_attr["answers"], ["《论语》"])

        # All three fields -> 3 blanks
        triple = content.parse_item(
            {
                "type": "passage",
                "title": "读书",
                "text": "心到眼到口到。\n心到最急。",
                "attribution": {"author": "朱熹", "period": "宋", "source": "《训学斋规》"},
            }
        )
        triple_attr = content.plan_targets(triple).targets[-1].card
        self.assertEqual(triple_attr["answers"], ["《训学斋规》", "宋", "朱熹"])

        # No attribution -> recitation targets only; preserves leading whitespace
        plain = content.parse_item(
            {"type": "passage", "text": "  Line one.\n  Line two."}
        )
        self.assertTrue(plain.text.startswith("  Line one."))
        plain_plan = content.plan_targets(plain)
        self.assertEqual([t.key for t in plain_plan.targets], ["line:1", "line:2"])

        # Mismatched quote + parenthesis does not get stripped asymmetrically.
        mixed_punct = content.parse_item(
            {"type": "passage", "text": "“君子务本”（《论语》）。\n学而时习之。"}
        )
        mixed_plan = content.plan_targets(mixed_punct)
        self.assertEqual(mixed_plan.targets[0].card["answers"], ["“君子务本”（《论语》）"])

    def test_passage_single_line_short_variants_never_hide_whole_text(self):
        cases = [
            "敏而好学，不耻下问。",
            "Hello world",
            "春眠不觉晓",
            "X",
        ]
        for text in cases:
            item = content.parse_item({"type": "passage", "text": text})
            plan = content.plan_targets(item)
            self.assertEqual(len(plan.targets), 1, text)
            card = plan.targets[0].card
            content.validate_card_content("cloze", card, max_blanks=1)
            self.assertNotEqual(card["prompt"].strip(), "___", text)

    def test_knowledge_plan_and_ai_decompose_knowledge(self):
        item = content.parse_item(
            {
                "type": "knowledge",
                "title": "都江堰",
                "text": "战国时期秦国蜀郡太守李冰主持修建了都江堰水利工程，使成都平原成为天府之国。",
            }
        )
        # Without llm: signals async planning.
        deferred = content.plan_targets(item)
        self.assertTrue(deferred.async_plan)
        self.assertEqual(deferred.targets, [])

        # Multi-target decomposition via mocked ai.request_json.
        mocked_response = {
            "ignored_examples": [],
            "targets": [
                {
                    "key": "builder",
                    "core_focus": "都江堰修建者",
                    "concept_type": "single",
                    "prompt": "战国时期主持修建都江堰水利工程的是___。",
                    "answers": ["李冰"],
                    "explanation": "秦国蜀郡太守李冰主持修建都江堰。",
                },
                {
                    "key": "builder",  # duplicate key should be deduplicated cleanly
                    "core_focus": "都江堰受益地区",
                    "concept_type": "single",
                    "prompt": "都江堰水利工程使___成为天府之国。",
                    "answers": ["成都平原"],
                    "explanation": "都江堰灌溉了成都平原。",
                },
            ],
        }
        with patch("arena.ai.request_json", return_value=mocked_response):
            plan = content.plan_targets(item, llm=ai)
        self.assertFalse(plan.async_plan)
        self.assertEqual([t.key for t in plan.targets], ["core:builder", "core:builder_2"])
        self.assertEqual(plan.targets[0].card["answers"], ["李冰"])
        self.assertEqual(plan.targets[1].card["answers"], ["成都平原"])

        # Malformed LLM decomposition (empty / >4 / mismatched blanks) raises ModelError.
        for bad in (
            {"targets": []},
            {"targets": [mocked_response["targets"][0]] * 5},
            {
                "targets": [
                    {
                        "key": "bad",
                        "prompt": "No blanks here.",
                        "answers": ["李冰"],
                        "explanation": "oops",
                    }
                ]
            },
        ):
            with patch("arena.ai.request_json", return_value=bad):
                with self.assertRaises(ai.ModelError):
                    content.plan_targets(item, llm=ai)

    def test_validate_card_content_invariants(self):
        # Valid cloze normalizes 4+ underscores to ___
        c = content.validate_card_content(
            "cloze",
            {"prompt": "A ____ B", "answers": ["x"], "explanation": "ok"},
        )
        self.assertEqual(c, {"format": "cloze", "prompt": "A ___ B", "answers": ["x"], "explanation": "ok"})

        # Cloze errors: mismatched blank count, >3 blanks, empty answer
        for bad in (
            {"prompt": "A ___ B", "answers": ["x", "y"], "explanation": "ok"},
            {"prompt": "___ ___ ___ ___", "answers": ["a", "b", "c", "d"], "explanation": "ok"},
            {"prompt": "A ___", "answers": [""], "explanation": "ok"},
        ):
            with self.assertRaises(ValueError):
                content.validate_card_content("cloze", bad)

        # Open Q&A errors: contains ___, missing reference, missing explanation, bad key_points
        for bad in (
            {"prompt": "What is ___?", "reference": "ref", "explanation": "exp"},
            {"prompt": "Why?", "reference": "", "explanation": "exp"},
            {"prompt": "Why?", "reference": "ref", "explanation": ""},
            {"prompt": "Why?", "reference": "ref", "key_points": "not-a-list", "explanation": "exp"},
        ):
            with self.assertRaises(ValueError):
                content.validate_card_content("open_qa", bad)

    def test_render_card_deterministic_vs_llm_and_rephrase(self):
        parsed = content.parse_item(PROSE_FIXTURE)
        plan = content.plan_targets(parsed)
        by_key = {t.key: t for t in plan.targets}

        # Deterministic template target renders without touching llm when previous is None.
        fake_llm = MagicMock()
        card, meta = content.render_card(parsed, by_key["gloss:u2:敏"], llm=fake_llm)
        fake_llm.render_target_card.assert_not_called()
        self.assertEqual(card["answers"], ["聪敏"])
        self.assertEqual(meta["generator"], "template")

        # Classical note target calls llm.render_target_card and validates open_qa output.
        llm_open_qa = {
            "prompt": "《古人谈读书（一）》中“是知也”运用了什么文言句式？",
            "reference": "判断句，句尾“也”表判断。",
            "key_points": ["判断句", "“也”表判断"],
            "explanation": "“是知也”用句尾“也”表示判断。",
        }
        with patch("arena.ai.request_json", return_value=llm_open_qa) as mock_req:
            note_card, note_meta = content.render_card(
                parsed, by_key["note:u1:0"], llm=ai
            )
        mock_req.assert_called_once()
        self.assertEqual(note_card["format"], "open_qa")
        self.assertEqual(note_card["key_points"], ["判断句", "“也”表判断"])
        self.assertEqual(note_meta["dimension"], "note")

        # Explicit rephrase (previous set) delegates even template targets to llm.
        rephrased_cloze = {
            "prompt": "在“敏而好学”这句话中，“敏”的含义是___。",
            "answers": ["聪敏"],
            "explanation": "“敏”指天资聪敏。",
        }
        with patch("arena.ai.request_json", return_value=rephrased_cloze) as mock_req:
            card2, meta2 = content.render_card(
                parsed,
                by_key["gloss:u2:敏"],
                previous=by_key["gloss:u2:敏"].card["prompt"],
                llm=ai,
            )
        mock_req.assert_called_once()
        self.assertEqual(card2["prompt"], rephrased_cloze["prompt"])
        self.assertEqual(meta2["previous_prompt"], by_key["gloss:u2:敏"].card["prompt"])

        # Passage recitation rephrase reconstructs prompt from item text and validates span.
        poem = content.parse_item(
            {"type": "passage", "title": "诗", "text": "第一句。\n第二句。"}
        )
        line1 = content.plan_targets(poem).targets[0]
        with patch(
            "arena.ai.request_json",
            return_value={"prompt": "ignored", "answers": ["第二句"], "explanation": "ok"},
        ):
            p_card, _ = content.render_card(poem, line1, previous="old", llm=ai)
        self.assertEqual(p_card["prompt"], "第一句。\n___。")
        self.assertEqual(p_card["answers"], ["第二句"])

    @override_settings(QUICK_SECONDS=10.0, EXTRA_BLANK_SECONDS=5.0, OPEN_QA_QUICK_SECONDS=18.0)
    def test_grading_policy_matrix_and_quick_seconds(self):
        k_cloze = content.policy_for("knowledge", "cloze")
        self.assertTrue(k_cloze.allow_partial_in_duel)
        self.assertTrue(k_cloze.hide_title_on_front)
        self.assertEqual(k_cloze.judge_mode, "semantic_cloze")
        self.assertEqual(k_cloze.feedback_question_reasons, content.CLOZE_QUESTION_REASONS)
        self.assertEqual(k_cloze.quick_seconds({"answers": ["a"]}), 10.0)
        self.assertEqual(k_cloze.quick_seconds({"answers": ["a", "b"]}), 15.0)

        p_recite = content.policy_for("passage", "cloze")
        self.assertFalse(p_recite.allow_partial_in_duel)
        self.assertTrue(p_recite.hide_title_on_front)
        self.assertEqual(p_recite.judge_mode, "verbatim")

        p_attr = content.policy_for("passage", "cloze", dimension="attribution")
        self.assertFalse(p_attr.allow_partial_in_duel)
        self.assertEqual(p_attr.judge_mode, "exact_term")

        c_cloze = content.policy_for("classical", "cloze")
        self.assertTrue(c_cloze.allow_partial_in_duel)
        self.assertFalse(c_cloze.hide_title_on_front)
        self.assertEqual(c_cloze.judge_mode, "semantic_cloze")
        self.assertEqual(c_cloze.feedback_question_reasons, content.CLOZE_QUESTION_REASONS)

        c_open = content.policy_for("classical", "open_qa")
        self.assertTrue(c_open.allow_partial_in_duel)
        self.assertFalse(c_open.hide_title_on_front)
        self.assertEqual(c_open.judge_mode, "open_qa")
        self.assertEqual(c_open.feedback_question_reasons, content.OPEN_QA_QUESTION_REASONS)
        self.assertEqual(c_open.quick_seconds({"reference": "x"}), 18.0)

        with self.assertRaises(ValueError):
            content.policy_for("unknown", "cloze")
        with self.assertRaises(ValueError):
            content.policy_for("classical", "mcq")

    def test_ai_judge_audio_open_qa_and_cloze_modes(self):
        wav = _sample_wav()
        open_policy = content.policy_for("classical", "open_qa")
        open_card = {
            "format": "open_qa",
            "prompt": "《示儿》表达了怎样的情感？",
            "reference": "表达了诗人至死不渝渴望国家统一的爱国情怀。",
            "key_points": ["爱国情怀", "渴望国家统一"],
            "explanation": "解析。",
        }
        captured = {}

        def fake_voice(role, messages):
            captured["role"] = role
            captured["messages"] = messages
            return {"units": ["partial"]}

        with patch.dict(os.environ, {"VOICE_MODEL": "test-voice-model"}), patch(
            "arena.ai.request_json", side_effect=fake_voice
        ):
            units, meta = ai.judge_audio(open_policy, open_card, wav)

        self.assertEqual(units, ["partial"])
        self.assertEqual(
            meta,
            {"voice_model": "test-voice-model", "kind": "classical", "judge_mode": "open_qa"},
        )
        self.assertEqual(captured["role"], "voice")
        sent_payload = json.loads(captured["messages"][1]["content"][0]["text"])
        self.assertEqual(sent_payload["reference"], open_card["reference"])
        self.assertEqual(sent_payload["key_points"], open_card["key_points"])

        # Wrong-length or invalid verdicts raise ModelError for open_qa.
        for bad in ({"units": []}, {"units": ["complete", "complete"]}, {"units": ["good"]}):
            with patch("arena.ai.request_json", return_value=bad):
                with self.assertRaises(ai.ModelError):
                    ai.judge_audio(open_policy, open_card, wav)

        # Cloze modes enforce len(units) == len(answers).
        attr_policy = content.policy_for("passage", "cloze", dimension="attribution")
        attr_card = {
            "format": "cloze",
            "prompt": "《示儿》的作者是___代的___。",
            "answers": ["宋", "陆游"],
            "explanation": "宋代陆游。",
        }
        with patch("arena.ai.request_json", return_value={"units": ["complete", "complete"]}):
            units2, meta2 = ai.judge_audio(attr_policy, attr_card, wav)
        self.assertEqual(units2, ["complete", "complete"])
        self.assertEqual(meta2["judge_mode"], "exact_term")

        with patch("arena.ai.request_json", return_value={"units": ["complete"]}):
            with self.assertRaises(ai.ModelError):
                ai.judge_audio(attr_policy, attr_card, wav)
