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
        keys = [t.key for t in plan.targets]
        self.assertEqual(len(keys), len(set(keys)))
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
        # structure, takeaways, title_translation, context_note, full_translation are excluded in v1.
        for excluded in (
            "structure",
            "takeaways",
            "title_translation",
            "context_note",
            "full_translation",
        ):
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

        # Unit translation back surfaces supplied context_note and full_translation,
        # while spoken grading reference stays scoped to the current unit.
        u1_trans = by_key["unit_trans:u1"].card
        self.assertEqual(
            u1_trans["reference"],
            "（我）本来就知道死后万事皆空，只是悲痛没能看见全国统一。",
        )
        self.assertNotIn("临终绝笔", u1_trans["reference"])
        self.assertNotIn("我本来就知道死后万事皆空……", u1_trans["reference"])
        self.assertIn("南宋诗人陆游临终绝笔。", u1_trans["explanation"])
        self.assertIn("我本来就知道死后万事皆空……", u1_trans["explanation"])

        # Only misconception (and notes when present) requires LLM rendering.
        mis = by_key["misconception:0"]
        self.assertTrue(mis.needs_llm)
        self.assertIsNone(mis.card)
        self.assertEqual(len(mis.spec["evidence_quotes"]), 2)

    def test_classical_prose_handles_polysemy_duplicate_terms_and_disambiguation(self):
        parsed = content.parse_item(PROSE_FIXTURE)
        self.assertEqual(parsed.payload["genre"], "文言文")
        plan = content.plan_targets(parsed)
        keys = [t.key for t in plan.targets]
        self.assertEqual(len(keys), len(set(keys)))
        by_key = {t.key: t for t in plan.targets}

        # Same term across units gets distinct keys via unit_id.
        self.assertIn("gloss:u2:敏", by_key)
        self.assertIn("gloss:u4:敏", by_key)
        self.assertEqual(by_key["gloss:u2:敏"].card["answers"], ["聪敏"])
        self.assertEqual(by_key["gloss:u4:敏"].card["answers"], ["勤勉"])

        # Same term listed twice in one unit gets distinct keys AND distinct prompts.
        self.assertIn("gloss:u1:知", by_key)
        self.assertIn("gloss:u1:知#2", by_key)
        zhi1 = by_key["gloss:u1:知"]
        zhi2 = by_key["gloss:u1:知#2"]
        self.assertNotEqual(zhi1.card["prompt"], zhi2.card["prompt"])
        self.assertIn("最后一个“知”", zhi1.card["prompt"])
        self.assertNotIn("智慧", zhi1.card["prompt"])
        self.assertIn("zhì", zhi1.card["explanation"])
        self.assertIn("第一个“知”", zhi2.card["prompt"])
        self.assertEqual(zhi2.card["answers"], ["知道"])
        self.assertIn("zhī", zhi2.card["explanation"])

        # Contextual quote in note (e.g. “是知也”中作通假) + no-note fallback + delimiter escaping.
        disambig_raw = {
            "type": "classical",
            "source_id": "PROSE_DISAMBIG",
            "genre": "文言文",
            "title": "论语节选",
            "translation": {
                "units": [
                    {
                        "id": 1,
                        "original": "知之为知之，不知为不知，是知也。",
                        "glosses": [
                            {
                                "term": "知",
                                "pinyin": "zhì",
                                "meaning": "智慧。",
                                "note": "“是知也”中作通假。",
                            },
                            {
                                "term": "知",
                                "pinyin": "zhī",
                                "meaning": "知道。",
                            },
                            {
                                "term": "知#2",
                                "meaning": "字面含井号词条。",
                            },
                        ],
                    }
                ]
            },
            "comprehension": {},
        }
        d_plan = content.plan_targets(content.parse_item(disambig_raw))
        d_keys = [t.key for t in d_plan.targets]
        self.assertEqual(len(d_keys), 3)
        self.assertEqual(len(d_keys), len(set(d_keys)))
        self.assertEqual(d_keys, ["gloss:u1:知", "gloss:u1:知#2", "gloss:u1:知%232"])
        d_by_key = {t.key: t for t in d_plan.targets}
        self.assertIn("“是知也”里的“知”", d_by_key["gloss:u1:知"].card["prompt"])
        self.assertIn("第一个“知”", d_by_key["gloss:u1:知#2"].card["prompt"])
        self.assertNotEqual(
            d_by_key["gloss:u1:知"].card["prompt"],
            d_by_key["gloss:u1:知#2"].card["prompt"],
        )

        # Two repeated glosses with an ambiguous shared quote (containing term twice)
        # must resolve occurrence once in planning and never re-extract the ambiguous note on render.
        ambig_quote_raw = {
            "type": "classical",
            "source_id": "PROSE_AMBIG_QUOTE",
            "genre": "文言文",
            "title": "读书",
            "translation": {
                "units": [
                    {
                        "id": 1,
                        "original": "余尝谓读书有三到，谓心到、眼到、口到。",
                        "glosses": [
                            {
                                "term": "谓",
                                "meaning": "说。",
                                "note": "见“谓读书有三到，谓心到”。",
                            },
                            {
                                "term": "谓",
                                "meaning": "指的是。",
                                "note": "见“谓读书有三到，谓心到”。",
                            },
                        ],
                    }
                ]
            },
            "comprehension": {},
        }
        aq_parsed = content.parse_item(ambig_quote_raw)
        aq_plan = content.plan_targets(aq_parsed)
        aq_keys = [t.key for t in aq_plan.targets]
        self.assertEqual(len(aq_keys), len(set(aq_keys)))
        self.assertNotIn("“谓读书有三到，谓心到”", aq_plan.targets[0].card["prompt"])
        self.assertNotIn("“谓读书有三到，谓心到”", aq_plan.targets[1].card["prompt"])
        self.assertNotEqual(
            aq_plan.targets[0].card["prompt"], aq_plan.targets[1].card["prompt"]
        )
        self.assertIn("第一个“谓”", aq_plan.targets[0].card["prompt"])
        self.assertIn("第二个“谓”", aq_plan.targets[1].card["prompt"])
        # Re-rendering through render_card uses the planned spec rather than re-inferring from note.
        rerendered_2, _ = content.render_card(aq_parsed, aq_plan.targets[1])
        self.assertEqual(rerendered_2["prompt"], aq_plan.targets[1].card["prompt"])

        # Shared multi-sense note: match the note clause to each gloss's pinyin/meaning
        # and reject quotes that repeat in orig (like "不知" in "不知为不知").
        shared_note = "“不知”的“知”读 zhī，指知道；“是知也”的“知”读 zhì，指智慧。"
        shared_sense_raw = {
            "type": "classical",
            "source_id": "PROSE_SHARED_NOTE",
            "genre": "文言文",
            "title": "论语节选",
            "translation": {
                "units": [
                    {
                        "id": 1,
                        "original": "知之为知之，不知为不知，是知也。",
                        "glosses": [
                            {
                                "term": "知",
                                "pinyin": "zhì",
                                "meaning": "智慧。",
                                "note": shared_note,
                            },
                            {
                                "term": "知",
                                "pinyin": "zhī",
                                "meaning": "知道。",
                                "note": shared_note,
                            },
                        ],
                    }
                ]
            },
            "comprehension": {},
        }
        ss_plan = content.plan_targets(content.parse_item(shared_sense_raw))
        zhi_wisdom, zhi_know = ss_plan.targets[0], ss_plan.targets[1]
        self.assertIn("“是知也”里的“知”", zhi_wisdom.card["prompt"])
        self.assertNotIn("“不知”", zhi_wisdom.card["prompt"])
        self.assertEqual(zhi_wisdom.card["answers"], ["智慧"])
        self.assertNotIn("“不知”", zhi_know.card["prompt"])
        self.assertIn("第一个“知”", zhi_know.card["prompt"])
        self.assertEqual(zhi_know.card["answers"], ["知道"])

        # Explicit valid occurrence is preserved even if note mentions another quote.
        explicit_occ_raw = {
            "type": "classical",
            "source_id": "PROSE_EXPLICIT_OCC",
            "genre": "文言文",
            "title": "论语节选",
            "translation": {
                "units": [
                    {
                        "id": 1,
                        "original": "知之为知之，不知为不知，是知也。",
                        "glosses": [
                            {
                                "term": "知",
                                "meaning": "智慧。",
                                "occurrence": 5,
                                "note": "见“是知也”作通假。",
                            }
                        ],
                    }
                ]
            },
            "comprehension": {},
        }
        eo_plan = content.plan_targets(content.parse_item(explicit_occ_raw))
        self.assertIn("第五个“知”", eo_plan.targets[0].card["prompt"])

        # A lone gloss for a term appearing multiple times without a note still gets an occurrence cue.
        lone_multi_raw = {
            "type": "classical",
            "source_id": "PROSE_LONE_MULTI",
            "genre": "文言文",
            "title": "读书",
            "translation": {
                "units": [
                    {
                        "id": 1,
                        "original": "余尝谓读书有三到，谓心到、眼到、口到。",
                        "glosses": [{"term": "谓", "meaning": "说。"}],
                    }
                ]
            },
            "comprehension": {},
        }
        lm_plan = content.plan_targets(content.parse_item(lone_multi_raw))
        self.assertEqual(len(lm_plan.targets), 1)
        self.assertIn("第一个“谓”", lm_plan.targets[0].card["prompt"])

        # Notes and misconceptions are marked needs_llm=True.
        self.assertTrue(by_key["note:u1:0"].needs_llm)
        self.assertIsNone(by_key["note:u1:0"].card)
        self.assertTrue(by_key["misconception:0"].needs_llm)

    def test_parse_and_plan_reject_malformed_raw_fields_with_problem(self):
        # Unhashable type raises Problem, not TypeError.
        for bad_type in (["passage"], {"kind": "passage"}, 123, []):
            with self.assertRaises(Problem):
                content.parse_item({"type": bad_type, "text": "第一句。\n第二句。"})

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

        # Falsy wrong-type containers (e.g. notes: {}, glosses: {}, key_details: {}) raise Problem.
        bad_notes_dict = {
            "type": "classical",
            "source_id": "BAD_NOTES",
            "genre": "文言文",
            "title": "篇",
            "translation": {
                "units": [
                    {"id": 1, "original": "学而时习之。", "translation": "学习。", "notes": {}}
                ]
            },
            "comprehension": {},
        }
        with self.assertRaises(Problem):
            content.parse_item(bad_notes_dict)

        bad_comp_dict = {
            "type": "classical",
            "source_id": "BAD_COMP",
            "genre": "文言文",
            "title": "篇",
            "translation": {
                "units": [{"id": 1, "original": "学而时习之。", "translation": "学习。"}]
            },
            "comprehension": {"key_details": {}},
        }
        with self.assertRaises(Problem):
            content.parse_item(bad_comp_dict)

        # Literal ___ in passage or classical source text raises Problem instead of ValueError.
        with self.assertRaises(Problem):
            content.parse_item({"type": "passage", "text": "第一句___。\n第二句。"})
        with self.assertRaises(Problem):
            content.plan_targets({"type": "passage", "text": "第一句___。\n第二句。"})

        classical_with_blanks = {
            "type": "classical",
            "source_id": "HAS_BLANK",
            "genre": "文言文",
            "title": "篇",
            "translation": {
                "units": [
                    {"id": 1, "original": "学而___习之。", "translation": "学习并温习。"}
                ]
            },
            "comprehension": {},
        }
        with self.assertRaises(Problem):
            content.parse_item(classical_with_blanks)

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

        # Invalid evidence_unit_ids elements (dict or unknown unit id) raise Problem.
        for bad_ev_ids in ([{"id": 1}], [999], [True]):
            bad_ev = {
                "type": "classical",
                "source_id": "BAD_EV",
                "genre": "文言文",
                "title": "篇",
                "translation": {
                    "units": [{"id": 1, "original": "学而时习之。", "translation": "学习。"}]
                },
                "comprehension": {
                    "misconceptions": [
                        {
                            "myth": "误解。",
                            "correction": "正解。",
                            "evidence_unit_ids": bad_ev_ids,
                        }
                    ]
                },
            }
            with self.assertRaises(Problem):
                content.parse_item(bad_ev)

        # Gloss category containing ___ stays on the card back and never breaks parse/plan.
        cat_blanks = {
            "type": "classical",
            "source_id": "CAT_BLANKS",
            "genre": "文言文",
            "title": "篇",
            "translation": {
                "units": [
                    {
                        "id": 1,
                        "original": "学而时习之。",
                        "glosses": [
                            {"term": "习", "category": "___", "meaning": "温习。"},
                            {"term": "习", "category": "___", "meaning": "实践。"},
                        ],
                    }
                ]
            },
            "comprehension": {},
        }
        cat_plan = content.plan_targets(content.parse_item(cat_blanks))
        self.assertEqual(len(cat_plan.targets), 2)
        for t in cat_plan.targets:
            self.assertEqual(t.card["prompt"].count("___"), 1)
            self.assertIn("词类：___", t.card["explanation"])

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
        self.assertEqual(attr_card["prompt"], "《示儿》：朝代/时期是___，作者是___。")

        # Quoted sentences keep closing punctuation attached and produce 1 card per sentence.
        quoted = content.parse_item(
            {"type": "passage", "text": "“学而时习之！”\n“温故而知新！”"}
        )
        quoted_plan = content.plan_targets(quoted)
        self.assertEqual([t.key for t in quoted_plan.targets], ["line:1", "line:2"])
        self.assertEqual(quoted_plan.targets[0].card["answers"], ["学而时习之"])
        self.assertEqual(quoted_plan.targets[0].card["prompt"], "“___！”\n“温故而知新！”")
        self.assertEqual(quoted_plan.targets[1].card["answers"], ["温故而知新"])
        self.assertEqual(quoted_plan.targets[1].card["prompt"], "“学而时习之！”\n“___！”")

        # Repeated lines with trailing space before punctuation get distinct masks and synced offsets.
        repeated = content.parse_item({"type": "passage", "text": "微风 !\n微风 !"})
        rep_plan = content.plan_targets(repeated)
        self.assertEqual([t.key for t in rep_plan.targets], ["line:1", "line:2"])
        self.assertEqual(rep_plan.targets[0].card["answers"], ["微风"])
        self.assertEqual(rep_plan.targets[0].card["prompt"], "___ !\n微风 !")
        self.assertEqual(rep_plan.targets[1].card["answers"], ["微风"])
        self.assertEqual(rep_plan.targets[1].card["prompt"], "微风 !\n___ !")
        for t in rep_plan.targets:
            s, e = t.spec["start"], t.spec["end"]
            self.assertEqual(repeated.text[s:e], t.spec["span"])

        # Punctuation-only passage text is rejected with Problem rather than empty plan.
        for punct_only in ("。！？", "“！”", "……", "   !!!  "):
            with self.assertRaises(Problem):
                content.parse_item({"type": "passage", "text": punct_only})
            with self.assertRaises(Problem):
                content.plan_targets({"type": "passage", "text": punct_only})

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
        self.assertEqual(tang_attr["prompt"], "《乞巧》：朝代/时期是___，作者是___。")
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

        # Overlapping title and source switches to a non-leaking text cue.
        overlap = content.parse_item(
            {
                "type": "passage",
                "title": "论语",
                "text": "学而时习之，不亦说乎？\n有朋自远方来，不亦乐乎？",
                "attribution": {"source": "《论语》"},
            }
        )
        overlap_attr = content.plan_targets(overlap).targets[-1].card
        self.assertEqual(overlap_attr["answers"], ["《论语》"])
        self.assertNotIn("论语", overlap_attr["prompt"])
        self.assertIn("学而时习之", overlap_attr["prompt"])

        # Overlapping title, source, and text prefix (including spaced formatting like 《论 语》)
        # still extracts the usable excerpt after the overlapping source name.
        for overlap_text in ("《论语》学而时习之不亦说乎。", "《论 语》学而时习之不亦说乎。"):
            overlap_prefix = content.parse_item(
                {
                    "type": "passage",
                    "title": "论语",
                    "text": overlap_text,
                    "attribution": {"source": "论语"},
                }
            )
            overlap_prefix_attr = content.plan_targets(overlap_prefix).targets[-1].card
            self.assertEqual(overlap_prefix_attr["answers"], ["论语"])
            self.assertNotIn("论语", overlap_prefix_attr["prompt"])
            self.assertNotIn("论 语", overlap_prefix_attr["prompt"])
            self.assertNotIn("这段原文", overlap_prefix_attr["prompt"])
            self.assertIn("学而时习之不亦说乎", overlap_prefix_attr["prompt"])

        # All three fields -> prefers 2 blanks (period + author), keeps single source of truth in spec.
        triple = content.parse_item(
            {
                "type": "passage",
                "title": "读书",
                "text": "心到眼到口到。\n心到最急。",
                "attribution": {"author": "朱熹", "period": "宋", "source": "《训学斋规》"},
            }
        )
        triple_target = content.plan_targets(triple).targets[-1]
        self.assertEqual(triple_target.card["answers"], ["宋", "朱熹"])
        self.assertEqual(triple_target.card["prompt"].count("___"), 2)
        self.assertIn("《训学斋规》", triple_target.card["explanation"])
        self.assertEqual(
            triple_target.spec,
            {"attribution": {"author": "朱熹", "period": "宋", "source": "《训学斋规》"}},
        )

        # Period-only attribution -> 1 blank
        period_only = content.parse_item(
            {
                "type": "passage",
                "title": "敕勒歌",
                "text": "天苍苍，野茫茫。\n风吹草低见牛羊。",
                "attribution": {"period": "北朝"},
            }
        )
        period_attr = content.plan_targets(period_only).targets[-1].card
        self.assertEqual(period_attr["answers"], ["北朝"])
        self.assertEqual(period_attr["prompt"].count("___"), 1)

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
            self.assertTrue(any(ch.isalnum() for ch in card["answers"][0]), text)

        # Short lines with punctuation keep punctuation as visible context and ask for words.
        punct_cases = [
            ("微风 ——", "风", "微___ ——"),
            ("微风——", "风", "微___——"),
            ("—— 微风", "风", "—— 微___"),
            ("A——B", "B", "A——___"),
            ("—— X ——", "X", "—— ___ ——"),
        ]
        for text, expected_ans, expected_prompt in punct_cases:
            item = content.parse_item({"type": "passage", "text": text})
            plan = content.plan_targets(item)
            self.assertEqual(len(plan.targets), 1, text)
            t = plan.targets[0]
            self.assertEqual(t.card["answers"], [expected_ans], text)
            self.assertEqual(t.card["prompt"], expected_prompt, text)
            self.assertEqual(text[t.spec["start"] : t.spec["end"]], expected_ans, text)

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

        # Single-concept decomposition succeeds in 1 LLM call and does not tell the
        # model to pick only a single best concept from the whole source.
        single_response = {
            "ignored_examples": [],
            "targets": [
                {
                    "key": "builder",
                    "core_focus": "都江堰修建者",
                    "source_quote": "李冰主持修建了都江堰水利工程",
                    "concept_type": "single",
                    "prompt": "战国时期主持修建都江堰水利工程的是___。",
                    "answers": ["李冰"],
                    "explanation": "秦国蜀郡太守李冰主持修建都江堰。",
                }
            ],
        }
        with patch("arena.ai.request_json", return_value=single_response) as mock_single:
            single_plan = content.plan_targets(item, llm=ai)
        mock_single.assert_called_once()
        sys_msg = mock_single.call_args[0][1][0]["content"]
        self.assertNotIn("single most valuable", sys_msg)
        self.assertFalse(single_plan.async_plan)
        self.assertEqual([t.key for t in single_plan.targets], ["core:builder"])
        self.assertEqual(single_plan.targets[0].card["answers"], ["李冰"])

        # Multi-target decomposition with distinct focuses allows slug collision dedup in 1 call.
        mocked_response = {
            "ignored_examples": [],
            "targets": [
                {
                    "key": "builder",
                    "core_focus": "都江堰修建者",
                    "source_quote": "李冰主持修建了都江堰水利工程",
                    "concept_type": "single",
                    "prompt": "战国时期主持修建都江堰水利工程的是___。",
                    "answers": ["李冰"],
                    "explanation": "秦国蜀郡太守李冰主持修建都江堰。",
                },
                {
                    "key": "builder",
                    "core_focus": "都江堰受益地区",
                    "source_quote": "使成都平原成为天府之国",
                    "concept_type": "single",
                    "prompt": "都江堰水利工程使___成为天府之国。",
                    "answers": ["成都平原"],
                    "explanation": "都江堰灌溉了成都平原。",
                },
            ],
        }
        with patch("arena.ai.request_json", return_value=mocked_response) as mock_multi:
            plan = content.plan_targets(item, llm=ai)
        mock_multi.assert_called_once()
        self.assertFalse(plan.async_plan)
        self.assertEqual([t.key for t in plan.targets], ["core:builder", "core:builder_2"])
        self.assertEqual(plan.targets[0].card["answers"], ["李冰"])
        self.assertEqual(plan.targets[1].card["answers"], ["成都平原"])

        # Malformed, duplicate-fact, packed-list, or answer-leaking decomposition raises ModelError.
        bad_cases = (
            {"targets": []},
            {"targets": [mocked_response["targets"][0]] * 5},
            # Missing / empty core_focus
            {
                "targets": [
                    {
                        "key": "nofocus",
                        "core_focus": "   ",
                        "source_quote": "李冰主持修建了都江堰水利工程",
                        "concept_type": "single",
                        "prompt": "修建者是___。",
                        "answers": ["李冰"],
                        "explanation": "解析。",
                    }
                ]
            },
            # single concept_type with 2 blanks
            {
                "targets": [
                    {
                        "key": "two_blanks",
                        "core_focus": "都江堰修建者与地区",
                        "source_quote": "李冰主持修建了都江堰水利工程，使成都平原成为天府之国",
                        "concept_type": "single",
                        "prompt": "___修建了都江堰，受益的是___。",
                        "answers": ["李冰", "成都平原"],
                        "explanation": "解析。",
                    }
                ]
            },
            # group concept_type with only 1 blank
            {
                "targets": [
                    {
                        "key": "one_blank_group",
                        "core_focus": "都江堰修建者",
                        "source_quote": "李冰主持修建了都江堰水利工程",
                        "concept_type": "group",
                        "prompt": "修建者是___。",
                        "answers": ["李冰"],
                        "explanation": "解析。",
                    }
                ]
            },
            # Two rephrasings of the same source fact with different keys/focuses/prompts
            {
                "targets": [
                    {
                        "key": "builder_a",
                        "core_focus": "都江堰修建者",
                        "source_quote": "李冰主持修建了都江堰水利工程",
                        "concept_type": "single",
                        "prompt": "战国时期主持修建都江堰水利工程的是___。",
                        "answers": ["李冰"],
                        "explanation": "解析1。",
                    },
                    {
                        "key": "builder_b",
                        "core_focus": "主持兴建都江堰的人",
                        "source_quote": "太守李冰主持修建了都江堰",
                        "concept_type": "single",
                        "prompt": "都江堰水利工程是由___主持兴建的。",
                        "answers": ["李冰"],
                        "explanation": "解析2。",
                    },
                ]
            },
            # Packed list inside a single blank
            {
                "targets": [
                    {
                        "key": "packed",
                        "core_focus": "修建者与地区",
                        "source_quote": "李冰主持修建了都江堰水利工程，使成都平原成为天府之国",
                        "concept_type": "single",
                        "prompt": "相关名词是___。",
                        "answers": ["李冰、成都平原"],
                        "explanation": "解析。",
                    }
                ]
            },
            # Visible blanked answer leaked in prompt
            {
                "targets": [
                    {
                        "key": "leaked",
                        "core_focus": "都江堰修建者",
                        "source_quote": "李冰主持修建了都江堰水利工程",
                        "concept_type": "single",
                        "prompt": "蜀郡太守李冰修建了都江堰，主持修建都江堰的是___。",
                        "answers": ["李冰"],
                        "explanation": "解析。",
                    }
                ]
            },
            # Duplicate normalized card with different keys and different focus wording
            {
                "targets": [
                    {
                        "key": "k1",
                        "core_focus": "都江堰修建者",
                        "source_quote": "李冰主持修建了都江堰水利工程",
                        "concept_type": "single",
                        "prompt": "主持修建都江堰的是___。",
                        "answers": ["李冰"],
                        "explanation": "解析1。",
                    },
                    {
                        "key": "k2",
                        "core_focus": "蜀郡太守姓名",
                        "source_quote": "李冰主持修建了都江堰水利工程",
                        "concept_type": "single",
                        "prompt": "主持修建都江堰的是___",
                        "answers": ["李冰"],
                        "explanation": "解析2。",
                    },
                ]
            },
            # Mismatched blank count
            {
                "targets": [
                    {
                        "key": "bad",
                        "core_focus": "修建者",
                        "source_quote": "李冰主持修建了都江堰水利工程",
                        "concept_type": "single",
                        "prompt": "No blanks here.",
                        "answers": ["李冰"],
                        "explanation": "oops",
                    }
                ]
            },
        )
        for bad in bad_cases:
            with patch("arena.ai.request_json", return_value=bad):
                with self.assertRaises(ai.ModelError):
                    content.plan_targets(item, llm=ai)

        # Packed list rejection covers "商鞅、韩非子" and benchmark packed pairs ("葡萄牙和西班牙"),
        # while preserving source-grounded fixed Chinese expressions ("意料之外，情理之中").
        legalism = content.parse_item(
            {"type": "knowledge", "title": "法家", "text": "战国法家代表人物包括商鞅、韩非子。"}
        )
        with patch(
            "arena.ai.request_json",
            return_value={
                "targets": [
                    {
                        "key": "reps",
                        "core_focus": "法家代表人物",
                        "source_quote": "商鞅、韩非子",
                        "concept_type": "single",
                        "prompt": "战国法家代表人物包括___。",
                        "answers": ["商鞅、韩非子"],
                        "explanation": "解析。",
                    }
                ]
            },
        ):
            with self.assertRaises(ai.ModelError):
                content.plan_targets(legalism, llm=ai)

        # Benchmark id=15: packed pair "葡萄牙和西班牙" and "葡萄牙以及西班牙" must be rejected.
        for conj_word in ("和", "以及"):
            age_of_discovery = content.parse_item(
                {
                    "type": "knowledge",
                    "title": "大航海时代",
                    "text": f"大航海时代又称“地理大发现时代”。葡萄牙{conj_word}西班牙率先开辟新航路。",
                }
            )
            with patch(
                "arena.ai.request_json",
                return_value={
                    "targets": [
                        {
                            "key": "pioneers",
                            "core_focus": "率先开辟新航路的两个国家",
                            "source_quote": f"葡萄牙{conj_word}西班牙率先开辟新航路",
                            "concept_type": "single",
                            "prompt": "率先开辟新航路的两个国家是___。",
                            "answers": [f"葡萄牙{conj_word}西班牙"],
                            "explanation": "两国率先开辟新航路。",
                        }
                    ]
                },
            ):
                with self.assertRaises(ai.ModelError):
                    content.plan_targets(age_of_discovery, llm=ai)

        # Single marked title containing "and" (e.g. 《Pride and Prejudice》) is allowed.
        austen = content.parse_item(
            {
                "type": "knowledge",
                "title": "简·奥斯汀",
                "text": "简·奥斯汀的代表作是《Pride and Prejudice》。",
            }
        )
        with patch(
            "arena.ai.request_json",
            return_value={
                "targets": [
                    {
                        "key": "work",
                        "core_focus": "简·奥斯汀代表作",
                        "source_quote": "简·奥斯汀的代表作是《Pride and Prejudice》",
                        "concept_type": "single",
                        "prompt": "简·奥斯汀的代表作是《___》。",
                        "answers": ["Pride and Prejudice"],
                        "explanation": "代表作为《Pride and Prejudice》。",
                    }
                ]
            },
        ):
            austen_plan = content.plan_targets(austen, llm=ai)
        self.assertEqual(austen_plan.targets[0].card["answers"], ["Pride and Prejudice"])

        # Benchmark id=11: source-grounded fixed expression "意料之外，情理之中" is accepted.
        ohenry = content.parse_item(
            {
                "type": "knowledge",
                "title": "欧·亨利式结尾",
                "text": "欧·亨利式结尾是意料之外，情理之中。情节在结尾突然反转，回看前文能找到相应的伏笔。",
            }
        )
        with patch(
            "arena.ai.request_json",
            return_value={
                "targets": [
                    {
                        "key": "ending_effect",
                        "core_focus": "欧·亨利式结尾的效果",
                        "source_quote": "欧·亨利式结尾是意料之外，情理之中",
                        "concept_type": "single",
                        "prompt": "欧·亨利式结尾的效果是___。",
                        "answers": ["意料之外，情理之中"],
                        "explanation": "欧·亨利式结尾的特点是意料之外，情理之中。",
                    }
                ]
            },
        ):
            ohenry_plan = content.plan_targets(ohenry, llm=ai)
        self.assertEqual(ohenry_plan.targets[0].card["answers"], ["意料之外，情理之中"])

        # One-character packed pair ("钠和氯") must also be rejected.
        salt_pair = content.parse_item(
            {"type": "knowledge", "title": "食盐组成", "text": "食盐由钠和氯两种元素组成。"}
        )
        with patch(
            "arena.ai.request_json",
            return_value={
                "targets": [
                    {
                        "key": "salt_pair",
                        "core_focus": "组成食盐的两种元素",
                        "source_quote": "食盐由钠和氯两种元素组成",
                        "concept_type": "single",
                        "prompt": "组成食盐的两种元素是___。",
                        "answers": ["钠和氯"],
                        "explanation": "食盐由钠和氯组成。",
                    }
                ]
            },
        ):
            with self.assertRaises(ai.ModelError):
                content.plan_targets(salt_pair, llm=ai)

        # Signed numeric & decimal grounding:
        # -8 cannot become 8; -8.5 cannot degrade to -8, 5, or altered quote -85.
        neg_temp_item = content.parse_item(
            {"type": "knowledge", "title": "负数表示", "text": "零下八摄氏度记作-8℃。"}
        )
        for bad_sign_quote in ("零下八摄氏度记作-8℃", "零下八摄氏度记作8℃"):
            with patch(
                "arena.ai.request_json",
                return_value={
                    "targets": [
                        {
                            "key": "temp",
                            "core_focus": "零下八摄氏度的记法",
                            "source_quote": bad_sign_quote,
                            "concept_type": "single",
                            "prompt": "零下八摄氏度记作___℃。",
                            "answers": ["8"],
                            "explanation": "错误去掉了负号。",
                        }
                    ]
                },
            ):
                with self.assertRaises(ai.ModelError):
                    content.plan_targets(neg_temp_item, llm=ai)

        decimal_temp_item = content.parse_item(
            {"type": "knowledge", "title": "负小数表示", "text": "零下八点五摄氏度记作-8.5℃。"}
        )
        for bad_quote, bad_ans in (
            ("零下八点五摄氏度记作-8.5℃", "-8"),
            ("零下八点五摄氏度记作-8.5℃", "5"),
            ("零下八点五摄氏度记作-8", "-8"),
            ("5℃", "5"),
            ("零下八点五摄氏度记作-85℃", "-85"),
        ):
            with patch(
                "arena.ai.request_json",
                return_value={
                    "targets": [
                        {
                            "key": "dec_temp",
                            "core_focus": "零下八点五摄氏度的记法",
                            "source_quote": bad_quote,
                            "concept_type": "single",
                            "prompt": "零下八点五摄氏度记作___℃。",
                            "answers": [bad_ans],
                            "explanation": "数值被截断或改写。",
                        }
                    ]
                },
            ):
                with self.assertRaises(ai.ModelError):
                    content.plan_targets(decimal_temp_item, llm=ai)

        with patch(
            "arena.ai.request_json",
            return_value={
                "targets": [
                    {
                        "key": "dec_temp",
                        "core_focus": "零下八点五摄氏度的记法",
                        "source_quote": "零下八点五摄氏度记作-8.5℃",
                        "concept_type": "single",
                        "prompt": "零下八点五摄氏度记作___℃。",
                        "answers": ["-8.5"],
                        "explanation": "零下八点五摄氏度记作-8.5℃。",
                    }
                ]
            },
        ):
            dec_plan = content.plan_targets(decimal_temp_item, llm=ai)
        self.assertEqual(dec_plan.targets[0].card["answers"], ["-8.5"])

        # Typographic U+2212 minus sign ("−8.5") must stay bound to the number.
        unicode_minus_item = content.parse_item(
            {"type": "knowledge", "title": "负小数记法", "text": "零下八点五摄氏度记作−8.5℃。"}
        )
        for bad_quote, bad_ans in (
            ("零下八点五摄氏度记作−8.5℃。", "8.5"),
            ("零下八点五摄氏度记作−8.5℃。", "8.5℃"),
            ("零下八点五摄氏度记作−8.5℃。", "−8"),
            ("零下八点五摄氏度记作−8.5℃。", "5"),
            ("零下八点五摄氏度记作−8", "−8"),
            ("8.5℃", "8.5"),
        ):
            with patch(
                "arena.ai.request_json",
                return_value={
                    "targets": [
                        {
                            "key": "uminus",
                            "core_focus": "零下八点五摄氏度的记法",
                            "source_quote": bad_quote,
                            "concept_type": "single",
                            "prompt": "零下八点五摄氏度记作___。",
                            "answers": [bad_ans],
                            "explanation": "负号或小数部分缺失。",
                        }
                    ]
                },
            ):
                with self.assertRaises(ai.ModelError):
                    content.plan_targets(unicode_minus_item, llm=ai)

        for good_ans in ("−8.5", "-8.5"):
            with patch(
                "arena.ai.request_json",
                return_value={
                    "targets": [
                        {
                            "key": "uminus",
                            "core_focus": "零下八点五摄氏度的记法",
                            "source_quote": "零下八点五摄氏度记作−8.5℃。",
                            "concept_type": "single",
                            "prompt": "零下八点五摄氏度记作___℃。",
                            "answers": [good_ans],
                            "explanation": "零下八点五摄氏度记作−8.5℃。",
                        }
                    ]
                },
            ):
                uminus_plan = content.plan_targets(unicode_minus_item, llm=ai)
            self.assertEqual(uminus_plan.targets[0].card["answers"], [good_ans])

        # Separate numbers across a period/newline must not be glued together during span verification.
        pi_item = content.parse_item(
            {
                "type": "knowledge",
                "title": "圆周率近似值",
                "text": "圆周率常用近似值为3.14。\n22/7也是一个近似值。",
            }
        )
        with patch(
            "arena.ai.request_json",
            return_value={
                "targets": [
                    {
                        "key": "pi_approx",
                        "core_focus": "圆周率常用小数近似值",
                        "source_quote": "圆周率常用近似值为3.14。",
                        "concept_type": "single",
                        "prompt": "圆周率常用近似值为___。",
                        "answers": ["3.14"],
                        "explanation": "圆周率常用近似值为3.14。",
                    }
                ]
            },
        ):
            pi_plan = content.plan_targets(pi_item, llm=ai)
        self.assertEqual(pi_plan.targets[0].card["answers"], ["3.14"])

        with patch(
            "arena.ai.request_json",
            return_value={
                "targets": [
                    {
                        "key": "pi_glued",
                        "core_focus": "拼接数字",
                        "source_quote": "圆周率常用近似值为3.1422",
                        "concept_type": "single",
                        "prompt": "圆周率常用近似值为___。",
                        "answers": ["3.1422"],
                        "explanation": "跨行拼接的数字应被拒绝。",
                    }
                ]
            },
        ):
            with self.assertRaises(ai.ModelError):
                content.plan_targets(pi_item, llm=ai)

        # Multi-codepoint lowercasing (Turkish İ -> i + combining dot above) must not crash span mapping.
        istanbul_item = content.parse_item(
            {
                "type": "knowledge",
                "title": "Türkiye geography",
                "text": "İstanbul is the largest city in Türkiye.",
            }
        )
        with patch(
            "arena.ai.request_json",
            return_value={
                "targets": [
                    {
                        "key": "istanbul",
                        "core_focus": "Largest city in Türkiye",
                        "source_quote": "İstanbul is the largest city in Türkiye.",
                        "concept_type": "single",
                        "prompt": "The largest city in Türkiye is ___.",
                        "answers": ["İstanbul"],
                        "explanation": "İstanbul is the largest city in Türkiye.",
                    }
                ]
            },
        ):
            istanbul_plan = content.plan_targets(istanbul_item, llm=ai)
        self.assertEqual(istanbul_plan.targets[0].card["answers"], ["İstanbul"])

        # Group decomposition: reject partial lists for 、, comma, and mixed separators
        # (including when source_quote is only a verbatim prefix of the 6-member list).
        for liushu_text, liushu_quote in (
            (
                "六书是传统解释汉字构造与使用的六类方式，分别是象形、指事、会意、形声、转注、假借。",
                "六书是传统解释汉字构造与使用的六类方式，分别是象形、指事、会意、形声、转注、假借",
            ),
            (
                "六书包括象形、指事、会意、形声、转注和假借。",
                "六书包括象形、指事、会意",
            ),
            (
                "六书包括象形，指事，会意，形声，转注和假借。",
                "六书包括象形，指事，会意，形声，转注和假借",
            ),
            (
                "六书包括象形，指事，会意，形声，转注和假借。",
                "六书包括象形，指事，会意",
            ),
            (
                "六书包括象形，指事，会意，形声，转注和假借，它们是古人总结出的六种造字和用字方法。",
                "六书包括象形，指事，会意，形声，转注和假借",
            ),
        ):
            liushu_item = content.parse_item(
                {"type": "knowledge", "title": "六书的名称与分类", "text": liushu_text}
            )
            for partial_group_items in (None, ["象形", "指事", "会意"]):
                entry = {
                    "key": "liushu",
                    "core_focus": "六书名称",
                    "source_quote": liushu_quote,
                    "concept_type": "group",
                    "prompt": "六书的名称是___、___和___。",
                    "answers": ["象形", "指事", "会意"],
                    "explanation": "六书有六类。",
                }
                if partial_group_items is not None:
                    entry["group_items"] = partial_group_items
                with patch("arena.ai.request_json", return_value={"targets": [entry]}):
                    with self.assertRaises(ai.ModelError):
                        content.plan_targets(liushu_item, llm=ai)

        # Mixed 、 and ， separators in a six-item list must still reject a 4-item prefix plan.
        mixed_liushu = content.parse_item(
            {
                "type": "knowledge",
                "title": "六书混合分隔",
                "text": "六书包括象形、指事、会意、形声，转注和假借。",
            }
        )
        with patch(
            "arena.ai.request_json",
            return_value={
                "targets": [
                    {
                        "key": "liushu_mixed",
                        "core_focus": "六书名称",
                        "source_quote": "六书包括象形、指事、会意、形声",
                        "concept_type": "group",
                        "group_items": ["象形", "指事", "会意", "形声"],
                        "prompt": "六书包括___、___、会意、形声。",
                        "answers": ["象形", "指事"],
                        "explanation": "遗漏转注和假借。",
                    }
                ]
            },
        ):
            with self.assertRaises(ai.ModelError):
                content.plan_targets(mixed_liushu, llm=ai)

        # Short trailing prose clause after a comma must NOT be counted as an extra list member.
        for inv_text, inv_quote, inv_prompt in (
            (
                "中国古代四大发明是造纸术、印刷术、火药、指南针，它们深刻影响了世界。",
                "中国古代四大发明是造纸术、印刷术、火药、指南针",
                "中国古代四大发明是___、___、火药、指南针。",
            ),
            (
                "中国古代四大发明是造纸术，印刷术，火药，指南针，它们深刻影响了世界。",
                "中国古代四大发明是造纸术，印刷术，火药，指南针",
                "中国古代四大发明是___，___，火药，指南针。",
            ),
        ):
            inv_item = content.parse_item(
                {"type": "knowledge", "title": "四大发明", "text": inv_text}
            )
            with patch(
                "arena.ai.request_json",
                return_value={
                    "targets": [
                        {
                            "key": "four_inventions",
                            "core_focus": "中国古代四大发明",
                            "source_quote": inv_quote,
                            "concept_type": "group",
                            "group_items": ["造纸术", "印刷术", "火药", "指南针"],
                            "prompt": inv_prompt,
                            "answers": ["造纸术", "印刷术"],
                            "explanation": "中国古代四大发明是造纸术、印刷术、火药、指南针。",
                        }
                    ]
                },
            ):
                inv_plan = content.plan_targets(inv_item, llm=ai)
            self.assertEqual(
                inv_plan.targets[0].spec["group_items"],
                ["造纸术", "印刷术", "火药", "指南针"],
            )

        # Unrelated larger list in another sentence does NOT break a valid two-item group target.
        med_with_oceans = content.parse_item(
            {
                "type": "knowledge",
                "title": "大洋与地中海",
                "text": (
                    "四大洋是太平洋、大西洋、印度洋和北冰洋。"
                    "地中海西面经直布罗陀海峡与大西洋相通，东南面经苏伊士运河与红海相通。"
                ),
            }
        )
        with patch(
            "arena.ai.request_json",
            return_value={
                "targets": [
                    {
                        "key": "med_passages",
                        "core_focus": "地中海的两个海上出入口",
                        "source_quote": "地中海西面经直布罗陀海峡与大西洋相通，东南面经苏伊士运河与红海相通",
                        "concept_type": "group",
                        "group_items": ["直布罗陀海峡", "苏伊士运河"],
                        "prompt": "地中海西面经___与大西洋相通，东南面经___与红海相通。",
                        "answers": ["直布罗陀海峡", "苏伊士运河"],
                        "explanation": "直布罗陀海峡连大西洋，苏伊士运河连红海。",
                    }
                ]
            },
        ):
            med_oceans_plan = content.plan_targets(med_with_oceans, llm=ai)
        self.assertEqual(
            med_oceans_plan.targets[0].card["answers"], ["直布罗陀海峡", "苏伊士运河"]
        )

        # Initial group plan with reversed answers or swapped subject (渤海) must be rejected at planning.
        for bad_med_init in (
            {
                "targets": [
                    {
                        "key": "med_rev",
                        "core_focus": "地中海的两个海上出入口",
                        "source_quote": "地中海西面经直布罗陀海峡与大西洋相通，东南面经苏伊士运河与红海相通",
                        "concept_type": "group",
                        "group_items": ["直布罗陀海峡", "苏伊士运河"],
                        "prompt": "地中海西面经___与大西洋相通，东南面经___与红海相通。",
                        "answers": ["苏伊士运河", "直布罗陀海峡"],
                        "explanation": "顺序颠倒。",
                    }
                ]
            },
            {
                "targets": [
                    {
                        "key": "med_bohai",
                        "core_focus": "地中海的两个海上出入口",
                        "source_quote": "地中海西面经直布罗陀海峡与大西洋相通，东南面经苏伊士运河与红海相通",
                        "concept_type": "group",
                        "group_items": ["直布罗陀海峡", "苏伊士运河"],
                        "prompt": "渤海西面经___与大西洋相通，东南面经___与红海相通。",
                        "answers": ["直布罗陀海峡", "苏伊士运河"],
                        "explanation": "主语被篡改。",
                    }
                ]
            },
        ):
            with patch("arena.ai.request_json", return_value=bad_med_init):
                with self.assertRaises(ai.ModelError):
                    content.plan_targets(med_with_oceans, llm=ai)

        # Two separate sentences restating the same 4 inventions cannot yield two complementary groups.
        restated_inventions = content.parse_item(
            {
                "type": "knowledge",
                "title": "四大发明",
                "text": (
                    "中国古代四大发明是造纸术、印刷术、火药和指南针。"
                    "后世常把造纸术、印刷术、火药和指南针合称为四大发明。"
                ),
            }
        )
        with patch(
            "arena.ai.request_json",
            return_value={
                "targets": [
                    {
                        "key": "inv_1",
                        "core_focus": "四大发明前两项",
                        "source_quote": "中国古代四大发明是造纸术、印刷术、火药和指南针",
                        "concept_type": "group",
                        "group_items": ["造纸术", "印刷术", "火药", "指南针"],
                        "prompt": "中国古代四大发明是___、___、火药和指南针。",
                        "answers": ["造纸术", "印刷术"],
                        "explanation": "解析。",
                    },
                    {
                        "key": "inv_2",
                        "core_focus": "四大发明后两项",
                        "source_quote": "后世常把造纸术、印刷术、火药和指南针合称为四大发明",
                        "concept_type": "group",
                        "group_items": ["造纸术", "印刷术", "火药", "指南针"],
                        "prompt": "中国古代四大发明是造纸术、印刷术、___和___。",
                        "answers": ["火药", "指南针"],
                        "explanation": "解析。",
                    },
                ]
            },
        ):
            with self.assertRaises(ai.ModelError):
                content.plan_targets(restated_inventions, llm=ai)

        # Two distinct disjoint groups (water & table salt) citing the same shared sentence are allowed.
        chem_item = content.parse_item(
            {
                "type": "knowledge",
                "title": "常见物质组成",
                "text": "水由氢和氧组成，食盐由钠和氯组成。",
            }
        )
        with patch(
            "arena.ai.request_json",
            return_value={
                "targets": [
                    {
                        "key": "water",
                        "core_focus": "水的组成元素",
                        "source_quote": "水由氢和氧组成，食盐由钠和氯组成",
                        "concept_type": "group",
                        "group_items": ["氢", "氧"],
                        "prompt": "水由___和___组成。",
                        "answers": ["氢", "氧"],
                        "explanation": "水由氢和氧组成。",
                    },
                    {
                        "key": "salt",
                        "core_focus": "食盐的组成元素",
                        "source_quote": "水由氢和氧组成，食盐由钠和氯组成",
                        "concept_type": "group",
                        "group_items": ["钠", "氯"],
                        "prompt": "食盐由___和___组成。",
                        "answers": ["钠", "氯"],
                        "explanation": "食盐由钠和氯组成。",
                    },
                ]
            },
        ):
            chem_plan = content.plan_targets(chem_item, llm=ai)
        self.assertEqual([t.key for t in chem_plan.targets], ["core:water", "core:salt"])

        inventions_item = content.parse_item(
            {
                "type": "knowledge",
                "title": "四大发明",
                "text": "中国古代四大发明是造纸术、印刷术、火药和指南针。",
            }
        )
        bad_group_plans = (
            # Missing visible unblanked members makes it ambiguous which pair is expected.
            {
                "targets": [
                    {
                        "key": "inv_missing_cue",
                        "core_focus": "中国古代四大发明",
                        "source_quote": "中国古代四大发明是造纸术、印刷术、火药和指南针",
                        "concept_type": "group",
                        "group_items": ["造纸术", "印刷术", "火药", "指南针"],
                        "prompt": "中国古代四大发明包括___和___。",
                        "answers": ["火药", "指南针"],
                        "explanation": "解析。",
                    }
                ]
            },
            # Ungrounded member "地动仪" in group_items must be rejected at planning time.
            {
                "targets": [
                    {
                        "key": "inv_ungrounded",
                        "core_focus": "中国古代四大发明",
                        "source_quote": "中国古代四大发明是造纸术、印刷术、火药和指南针",
                        "concept_type": "group",
                        "group_items": ["造纸术", "印刷术", "火药", "指南针", "地动仪"],
                        "prompt": "中国古代四大发明是造纸术、印刷术、地动仪、___和___。",
                        "answers": ["火药", "指南针"],
                        "explanation": "解析。",
                    }
                ]
            },
        )
        for bad_gp in bad_group_plans:
            with patch("arena.ai.request_json", return_value=bad_gp):
                with self.assertRaises(ai.ModelError):
                    content.plan_targets(inventions_item, llm=ai)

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

        # Classical note target calls llm.render_target_card and aligns prompt with rubric.
        llm_open_qa = {
            "prompt": "《古人谈读书（一）》中“是知也”运用了什么文言句式？请结合句中关键词说明依据。",
            "reference": "判断句，句尾“也”表判断。",
            "key_points": ["判断句", "“也”表判断"],
            "explanation": "“是知也”用句尾“也”表示判断。",
        }
        with patch("arena.ai.request_json", return_value=llm_open_qa) as mock_req:
            note_card, note_meta = content.render_card(
                parsed, by_key["note:u1:0"], llm=ai
            )
        mock_req.assert_called_once()
        note_sys = mock_req.call_args[0][1][0]["content"]
        self.assertIn("textual basis", note_sys)
        self.assertEqual(note_card["format"], "open_qa")
        self.assertEqual(note_card["key_points"], ["判断句", "“也”表判断"])
        self.assertEqual(note_meta["dimension"], "note")

        # Note prompt leaking note_type, short reference/checkpoint, missing key_points,
        # or grading a textual-basis checkpoint the prompt never asked for raises ModelError.
        for bad_note in (
            {
                "prompt": "这是判断句，请指出它的句式。",
                "reference": "判断句。",
                "key_points": ["判断句"],
                "explanation": "用“也”表判断。",
            },
            {
                "prompt": "“是知也”的“也”表判断。请说说它的作用。",
                "reference": "表判断",
                "key_points": ["表判断"],
                "explanation": "句尾“也”表判断。",
            },
            {
                "prompt": "“是知也”以“也”字收尾；哪个字标志这种句式？",
                "reference": "也",
                "key_points": ["也"],
                "explanation": "句尾“也”字标志判断句。",
            },
            {
                "prompt": "《古人谈读书（一）》中“是知也”运用了什么文言句式？",
                "reference": "判断句，句尾“也”表判断。",
                "key_points": ["判断句", "“也”表判断"],
                "explanation": "用“也”表判断。",
            },
            {
                "prompt": "请指出《古人谈读书（一）》中“是知也”运用的文言句式。",
                "reference": "判断句，句尾“也”表判断。",
                "key_points": ["判断句", "“也”表判断"],
                "explanation": "用“也”表判断。",
            },
            {
                "prompt": "请判断出《古人谈读书（一）》中“是知也”用了什么句式？",
                "reference": "判断句，句尾“也”表判断。",
                "key_points": ["判断句", "“也”表判断"],
                "explanation": "用“也”表判断。",
            },
            {
                "prompt": "《古人谈读书（一）》中“是知也”是什么句式？",
                "reference": "判断句。",
                "explanation": "用“也”表判断。",
            },
            {
                "prompt": "《古人谈读书（一）》中“是知也”是什么句式？",
                "reference": "判断句。",
                "key_points": [],
                "explanation": "用“也”表判断。",
            },
        ):
            with patch("arena.ai.request_json", return_value=bad_note):
                with self.assertRaises(ai.ModelError):
                    content.render_card(parsed, by_key["note:u1:0"], llm=ai)

        # Single-checkpoint note asking only for the sentence type succeeds when rubric matches.
        with patch(
            "arena.ai.request_json",
            return_value={
                "prompt": "《古人谈读书（一）》中“是知也”运用了什么文言句式？",
                "reference": "判断句。",
                "key_points": ["判断句"],
                "explanation": "“是知也”用句尾“也”表示判断。",
            },
        ):
            single_pt_note, _ = content.render_card(parsed, by_key["note:u1:0"], llm=ai)
        self.assertEqual(single_pt_note["key_points"], ["判断句"])

        # Verified subquote ("何陋之有？" inside "孔子云：何陋之有？") is allowed while
        # printing the answer outside the quote is rejected.
        loushiming = content.parse_item(
            {
                "type": "classical",
                "source_id": "PROSE_LSM",
                "genre": "文言文",
                "title": "陋室铭",
                "translation": {
                    "units": [
                        {
                            "id": 1,
                            "original": "孔子云：何陋之有？",
                            "notes": [
                                {
                                    "type": "宾语前置",
                                    "explanation": "“何陋之有”即“有何陋”，宾语“何陋”前置。",
                                }
                            ],
                        }
                    ]
                },
                "comprehension": {},
            }
        )
        lsm_note = content.plan_targets(loushiming).targets[0]
        with patch(
            "arena.ai.request_json",
            return_value={
                "prompt": "《陋室铭》“何陋之有？”的宾语是“何陋”。请指出宾语是哪两个字。",
                "reference": "何陋",
                "key_points": ["何陋"],
                "explanation": "宾语为“何陋”。",
            },
        ):
            with self.assertRaises(ai.ModelError):
                content.render_card(loushiming, lsm_note, llm=ai)

        with patch(
            "arena.ai.request_json",
            return_value={
                "prompt": "《陋室铭》中“何陋之有？”运用了倒装句式，请指出句中前置的宾语是哪两个字？",
                "reference": "何陋",
                "key_points": ["何陋"],
                "explanation": "“何陋之有”即“有何陋”，前置宾语是“何陋”。",
            },
        ):
            lsm_card, _ = content.render_card(loushiming, lsm_note, llm=ai)
        self.assertEqual(lsm_card["reference"], "何陋")

        # Quoted question mark or declarative prefix ("表达效果很强") must NOT satisfy the evidence
        # requirement for multi-checkpoint note cards, while explicit evidence asks and
        # one-checkpoint type-only cards still succeed.
        for bad_note_prompt in (
            "《陋室铭》中“何陋之有？”使用了什么文言句式？",
            "这句话的表达效果很强。《陋室铭》中“何陋之有？”使用了什么文言句式？",
        ):
            with patch(
                "arena.ai.request_json",
                return_value={
                    "prompt": bad_note_prompt,
                    "reference": "宾语前置，“何陋”是“有”的宾语。",
                    "key_points": ["宾语前置", "“何陋”是“有”的宾语"],
                    "explanation": "问句中只问句式，未问依据。",
                },
            ):
                with self.assertRaises(ai.ModelError):
                    content.render_card(loushiming, lsm_note, llm=ai)

        with patch(
            "arena.ai.request_json",
            return_value={
                "prompt": "《陋室铭》中“何陋之有？”使用了什么文言句式？请说明判断依据。",
                "reference": "宾语前置，“何陋”是“有”的宾语。",
                "key_points": ["宾语前置", "“何陋”是“有”的宾语"],
                "explanation": "同时提问了句式与判断依据。",
            },
        ):
            lsm_with_evidence, _ = content.render_card(loushiming, lsm_note, llm=ai)
        self.assertEqual(len(lsm_with_evidence["key_points"]), 2)

        with patch(
            "arena.ai.request_json",
            return_value={
                "prompt": "《陋室铭》中“何陋之有？”使用了什么文言句式？",
                "reference": "宾语前置。",
                "key_points": ["宾语前置"],
                "explanation": "单检查点仅考句式名称。",
            },
        ):
            lsm_type_only, _ = content.render_card(loushiming, lsm_note, llm=ai)
        self.assertEqual(lsm_type_only["key_points"], ["宾语前置"])

        # Quoted question mark inside a misconception premise must NOT satisfy the reason ask.
        lsm_mis_item = content.parse_item(
            {
                "type": "classical",
                "source_id": "loushiming_mis",
                "title": "陋室铭",
                "genre": "文言文",
                "translation": {
                    "units": [
                        {
                            "id": 1,
                            "original": "孔子云：何陋之有？",
                            "translation": "孔子说：有什么简陋的呢？",
                        }
                    ]
                },
                "comprehension": {
                    "misconceptions": [
                        {
                            "myth": "认为“何陋之有？”是在抱怨住处简陋。",
                            "correction": "“何陋之有？”是反问句，意为“没有什么简陋的”，表达安贫乐道的情怀。",
                            "evidence_unit_ids": [1],
                        }
                    ]
                },
            }
        )
        lsm_mis_target = next(
            t for t in content.plan_targets(lsm_mis_item).targets if t.dimension == "misconception"
        )
        with patch(
            "arena.ai.request_json",
            return_value={
                "prompt": "有人认为“何陋之有？”是在抱怨住处简陋，你同意吗？",
            },
        ):
            with self.assertRaises(ai.ModelError):
                content.render_card(lsm_mis_item, lsm_mis_target, llm=ai)

        with patch(
            "arena.ai.request_json",
            return_value={
                "prompt": "《陋室铭》中，有人认为“何陋之有？”是在抱怨住处简陋，你同意吗？为什么？",
            },
        ):
            lsm_mis_card, _ = content.render_card(lsm_mis_item, lsm_mis_target, llm=ai)
        self.assertEqual(
            lsm_mis_card["reference"],
            "“何陋之有？”是反问句，意为“没有什么简陋的”，表达安贫乐道的情怀。",
        )

        # Successful classical misconception rendering passes full spec, requests prompt only,
        # and derives authoritative reference/key_points from target.spec.correction.
        llm_mis = {
            "prompt": "《古人谈读书（一）》中，有人把“不耻下问”理解成“不要觉得问问题丢脸”，这样理解准确吗？为什么？",
        }
        with patch("arena.ai.request_json", return_value=llm_mis) as mock_mis:
            mis_card, mis_meta = content.render_card(
                parsed, by_key["misconception:0"], llm=ai
            )
        mock_mis.assert_called_once()
        sent_system = mock_mis.call_args[0][1][0]["content"]
        self.assertIn("key: prompt (string)", sent_system)
        self.assertNotIn("key_points (array", sent_system)
        sent_user = json.loads(mock_mis.call_args[0][1][1]["content"])
        self.assertEqual(sent_user["target"]["dimension"], "misconception")
        self.assertEqual(
            sent_user["target"]["spec"]["myth"],
            "把“不耻下问”理解成不要觉得问问题丢脸。",
        )
        self.assertEqual(
            sent_user["target"]["spec"]["correction"],
            "“下问”特指向地位、学问不如自己的人请教。",
        )
        self.assertEqual(
            sent_user["target"]["spec"]["evidence_quotes"],
            ["敏而好学，不耻下问。"],
        )
        self.assertEqual(mis_card["format"], "open_qa")
        self.assertEqual(
            mis_card["reference"], "“下问”特指向地位、学问不如自己的人请教。"
        )
        self.assertEqual(
            mis_card["key_points"], ["“下问”特指向地位、学问不如自己的人请教。"]
        )
        self.assertEqual(mis_meta["dimension"], "misconception")

        # Ordinary framing rephrase keeping the assigned myth on refresh succeeds.
        with patch(
            "arena.ai.request_json",
            return_value={
                "prompt": "读《古人谈读书（一）》时，有同学把“不耻下问”理解成不要觉得问问题丢脸，你同意吗？请说明理由。",
            },
        ):
            refreshed_mis, _ = content.render_card(
                parsed,
                by_key["misconception:0"],
                previous=mis_card["prompt"],
                llm=ai,
            )
        self.assertEqual(
            refreshed_mis["reference"], "“下问”特指向地位、学问不如自己的人请教。"
        )

        # Swapping to another misconception, splitting subject/claim across sentences, or changing
        # the claim about "不耻下问" must be rejected on both initial render and refresh.
        for swapped_prompt in (
            "《古人谈读书（一）》提到了“不耻下问”。有人认为“敏而好学”就是不要觉得问问题丢脸，你同意吗？为什么？",
            "《古人谈读书（一）》中，有人认为“敏而好学”的“敏”指勤勉，你同意吗？为什么？",
            "《古人谈读书（一）》中，有人认为“不耻下问”是指向地位高的人请教，你同意吗？为什么？",
        ):
            for prev_prompt in (None, mis_card["prompt"]):
                with patch(
                    "arena.ai.request_json",
                    return_value={"prompt": swapped_prompt},
                ):
                    with self.assertRaises(ai.ModelError):
                        content.render_card(
                            parsed,
                            by_key["misconception:0"],
                            previous=prev_prompt,
                            llm=ai,
                        )

        # Even if the model returns a negated or contradictory reference/checkpoint,
        # render_card keeps target.spec.correction authoritative for grading.
        for model_contradiction in (
            {
                "prompt": "《古人谈读书（一）》中，如果有人把“不耻下问”理解成不要觉得问问题丢脸，这样理解对吗？为什么？",
                "reference": "“下问”并非特指向地位、学问不如自己的人请教。",
                "key_points": ["“下问”并非特指向地位、学问不如自己的人请教。"],
                "explanation": "错误否定。",
            },
            {
                "prompt": "《古人谈读书（一）》中，有人把“不耻下问”理解成不要觉得问问题丢脸，这样理解可以吗？为什么？",
                "reference": "可以，这句话只强调敢于提问，并不限制向什么人请教。",
                "key_points": ["不限定请教对象"],
                "explanation": "与原文纠正相矛盾。",
            },
            {
                "prompt": "《古人谈读书（一）》中，有人把“不耻下问”理解成“不要觉得问问题丢脸”，这样对吗？正确的理解是什么？",
                "reference": "正确的理解是：“下问”特指向地位、学问不如自己的人请教。",
                "key_points": ["“下问”指请教不如自己的人"],
                "explanation": "以“正确的理解是”开头不应被误拒。",
            },
        ):
            with patch("arena.ai.request_json", return_value=model_contradiction):
                safe_mis, _ = content.render_card(
                    parsed, by_key["misconception:0"], llm=ai
                )
            self.assertEqual(
                safe_mis["reference"], "“下问”特指向地位、学问不如自己的人请教。"
            )
            self.assertEqual(
                safe_mis["key_points"], ["“下问”特指向地位、学问不如自己的人请教。"]
            )
            self.assertNotIn("并非", safe_mis["reference"])
            self.assertNotIn("不限定请教对象", safe_mis["key_points"])
            with patch(
                "arena.ai.request_json", return_value={"units": ["complete"]}
            ) as mock_voice:
                ai.judge_audio(
                    content.policy_for("classical", "open_qa"),
                    safe_mis,
                    _sample_wav(),
                )
            voice_user = json.loads(mock_voice.call_args[0][1][1]["content"][0]["text"])
            self.assertEqual(
                voice_user["reference"], "“下问”特指向地位、学问不如自己的人请教。"
            )
            self.assertNotIn("并非", json.dumps(voice_user, ensure_ascii=False))

        # Misconception prompt leaking correction or failing to ask for reason raises ModelError
        # (including when "解释" only appears in the premise).
        for bad_mis in (
            {
                "prompt": "把“不耻下问”理解成不要觉得问问题丢脸，其实“下问”特指向地位、学问不如自己的人请教，对吗？为什么？",
            },
            {
                "prompt": "《古人谈读书（一）》中，有人把“不耻下问”理解成“不要觉得问问题丢脸”，这样理解准确吗？",
            },
            {
                "prompt": "有人解释把“不耻下问”理解成不要觉得问问题丢脸，这样理解准确吗？",
            },
            {
                "prompt": "有人说应该把“不耻下问”理解成不要觉得问问题丢脸，这样对吗？",
            },
        ):
            with patch("arena.ai.request_json", return_value=bad_mis):
                with self.assertRaises(ai.ModelError):
                    content.render_card(parsed, by_key["misconception:0"], llm=ai)

        # Explicit rephrase of a gloss must retain its deterministic gloss stem bound to the blank;
        # two-unit comparisons, wrong-unit-only, or unqualified prompts must be rejected.
        for bad_gloss_rephrase in (
            {
                "prompt": "“敏而好学，不耻下问。”和“敏以求之”中的“敏”含义不同。后一句的“敏”是指___。",
                "answers": ["聪敏"],
                "explanation": "two-unit swap",
            },
            {
                "prompt": "“敏以求之”中的“敏”是什么意思：___。",
                "answers": ["聪敏"],
                "explanation": "wrong unit",
            },
            {
                "prompt": "这篇文章中的“敏”是什么意思：___。",
                "answers": ["聪敏"],
                "explanation": "missing context",
            },
        ):
            with patch("arena.ai.request_json", return_value=bad_gloss_rephrase):
                with self.assertRaises(ai.ModelError):
                    content.render_card(
                        parsed,
                        by_key["gloss:u2:敏"],
                        previous=by_key["gloss:u2:敏"].card["prompt"],
                        llm=ai,
                    )

        gloss_stem = by_key["gloss:u2:敏"].card["prompt"]
        rephrased_cloze = {
            "prompt": f"请结合语境作答：\n{gloss_stem}",
            "answers": ["聪敏"],
            "explanation": "short",
        }
        with patch("arena.ai.request_json", return_value=rephrased_cloze) as mock_req:
            card2, meta2 = content.render_card(
                parsed,
                by_key["gloss:u2:敏"],
                previous=gloss_stem,
                llm=ai,
            )
        mock_req.assert_called_once()
        self.assertEqual(card2["prompt"], rephrased_cloze["prompt"])
        self.assertEqual(card2["explanation"], by_key["gloss:u2:敏"].card["explanation"])
        self.assertEqual(meta2["previous_prompt"], gloss_stem)

        # Classical unit_translation rephrase keeps original unit, grading reference, and back context.
        poem_parsed = content.parse_item(POEM_FINAL_FIXTURE)
        poem_by_key = {t.key: t for t in content.plan_targets(poem_parsed).targets}
        u1_target = poem_by_key["unit_trans:u1"]
        # Wrong-unit mock (switches to u2) must be rejected.
        with patch(
            "arena.ai.request_json",
            return_value={
                "prompt": "请翻译《示儿》中的“王师北定中原日，家祭无忘告乃翁。”",
                "reference": "当朝廷军队向北平定中原那一天，家祭时千万别忘了告诉你们的父亲。",
                "key_points": [],
                "explanation": "译文。",
            },
        ):
            with self.assertRaises(ai.ModelError):
                content.render_card(
                    poem_parsed, u1_target, previous=u1_target.card["prompt"], llm=ai
                )
        # Valid rephrase keeps u1 original, reference, key_points, and context_note/full_translation on back.
        with patch(
            "arena.ai.request_json",
            return_value={
                "prompt": "在《示儿》中，“死去元知万事空，\n但悲不见九州同。”这两句诗是什么意思？",
                "reference": u1_target.card["reference"],
                "key_points": [],
                "explanation": "简化说明。",
            },
        ):
            u1_rephrased, _ = content.render_card(
                poem_parsed, u1_target, previous=u1_target.card["prompt"], llm=ai
            )
        self.assertNotEqual(u1_rephrased["prompt"], u1_target.card["prompt"])
        self.assertEqual(u1_rephrased["reference"], u1_target.card["reference"])
        self.assertEqual(u1_rephrased["key_points"], u1_target.card["key_points"])
        self.assertIn("南宋诗人陆游临终绝笔。", u1_rephrased["explanation"])
        self.assertIn("我本来就知道死后万事皆空……", u1_rephrased["explanation"])

        # Targeted knowledge refresh starting from plan_targets:
        # cannot switch fact (even with same answer 李白) or drop sign ("-8" -> "8").
        libai_item = content.parse_item(
            {
                "type": "knowledge",
                "title": "李白诗作",
                "text": "李白写了《静夜思》，也写了《望庐山瀑布》。",
            }
        )
        with patch(
            "arena.ai.request_json",
            return_value={
                "targets": [
                    {
                        "key": "jingye",
                        "core_focus": "静夜思作者",
                        "source_quote": "李白写了《静夜思》",
                        "concept_type": "single",
                        "prompt": "《静夜思》的作者是___。",
                        "answers": ["李白"],
                        "explanation": "李白写了《静夜思》。",
                    }
                ]
            },
        ):
            libai_target = content.plan_targets(libai_item, llm=ai).targets[0]
        # Switching to 《望庐山瀑布》 with same answer 李白 must be rejected.
        with patch(
            "arena.ai.request_json",
            return_value={
                "prompt": "《望庐山瀑布》的作者是___。",
                "answers": ["李白"],
                "explanation": "李白写了《望庐山瀑布》。",
            },
        ) as mock_k_bad:
            with self.assertRaises(ai.ModelError):
                content.render_card(
                    libai_item,
                    libai_target,
                    previous=libai_target.card["prompt"],
                    llm=ai,
                )
        self.assertNotIn("single most valuable", mock_k_bad.call_args[0][1][0]["content"])
        # Valid anchored framing around the planned stem succeeds.
        with patch(
            "arena.ai.request_json",
            return_value={
                "prompt": "请回忆唐代名诗：《静夜思》的作者是___。",
                "answers": ["李白"],
                "explanation": "李白写了《静夜思》。",
            },
        ):
            libai_refreshed, _ = content.render_card(
                libai_item,
                libai_target,
                previous=libai_target.card["prompt"],
                llm=ai,
            )
        self.assertEqual(libai_refreshed["answers"], ["李白"])
        self.assertIn("《静夜思》的作者是___。", libai_refreshed["prompt"])

        # Signed numeric answer ("-8") must never silently become "8" on refresh.
        temp_item = content.parse_item(
            {
                "type": "knowledge",
                "title": "负数表示",
                "text": "零下八摄氏度记作-8℃。",
            }
        )
        with patch(
            "arena.ai.request_json",
            return_value={
                "targets": [
                    {
                        "key": "neg_temp",
                        "core_focus": "零下八摄氏度的记法",
                        "source_quote": "零下八摄氏度记作-8℃",
                        "concept_type": "single",
                        "prompt": "零下八摄氏度记作___℃。",
                        "answers": ["-8"],
                        "explanation": "零下温度用负号表示，记作-8℃。",
                    }
                ]
            },
        ):
            temp_target = content.plan_targets(temp_item, llm=ai).targets[0]
        with patch(
            "arena.ai.request_json",
            return_value={
                "prompt": "请填写数字：零下八摄氏度记作___℃。",
                "answers": ["8"],
                "explanation": "错误去掉了负号。",
            },
        ):
            with self.assertRaises(ai.ModelError):
                content.render_card(
                    temp_item,
                    temp_target,
                    previous=temp_target.card["prompt"],
                    llm=ai,
                )

        # Benchmark #44 non-interchangeable ordered group: reversing answers or changing subject
        # (地中海 -> 渤海) must be rejected on refresh while preserving completed statement succeeds.
        med_item = content.parse_item(
            {
                "type": "knowledge",
                "title": "地中海的位置与出入口",
                "text": "地中海西面经直布罗陀海峡与大西洋相通，东南面经苏伊士运河与红海相通。",
            }
        )
        with patch(
            "arena.ai.request_json",
            return_value={
                "targets": [
                    {
                        "key": "med_passages",
                        "core_focus": "地中海的两个海上出入口",
                        "source_quote": "地中海西面经直布罗陀海峡与大西洋相通，东南面经苏伊士运河与红海相通",
                        "concept_type": "group",
                        "group_items": ["直布罗陀海峡", "苏伊士运河"],
                        "prompt": "地中海西面经___与大西洋相通，东南面经___与红海相通。",
                        "answers": ["直布罗陀海峡", "苏伊士运河"],
                        "explanation": "直布罗陀海峡连大西洋，苏伊士运河连红海。",
                    }
                ]
            },
        ):
            med_target = content.plan_targets(med_item, llm=ai).targets[0]

        for bad_med in (
            {
                "prompt": "请补全：地中海西面经___与大西洋相通，东南面经___与红海相通。",
                "answers": ["苏伊士运河", "直布罗陀海峡"],
                "explanation": "顺序颠倒。",
            },
            {
                "prompt": "渤海西面经___与大西洋相通，东南面经___与红海相通。",
                "answers": ["直布罗陀海峡", "苏伊士运河"],
                "explanation": "篡改主语。",
            },
        ):
            with patch("arena.ai.request_json", return_value=bad_med):
                with self.assertRaises(ai.ModelError):
                    content.render_card(
                        med_item, med_target, previous=med_target.card["prompt"], llm=ai
                    )

        with patch(
            "arena.ai.request_json",
            return_value={
                "prompt": "请补全：地中海西面经___与大西洋相通，东南面经___与红海相通。",
                "answers": ["直布罗陀海峡", "苏伊士运河"],
                "explanation": "直布罗陀海峡连大西洋，苏伊士运河连红海。",
            },
        ):
            med_refreshed, _ = content.render_card(
                med_item, med_target, previous=med_target.card["prompt"], llm=ai
            )
        self.assertEqual(med_refreshed["answers"], ["直布罗陀海峡", "苏伊士运河"])

        # Group target rotation starting from plan_targets:
        # allows rotating blank slots while keeping completed_stem unchanged and unblanked members visible.
        group_item = content.parse_item(
            {
                "type": "knowledge",
                "title": "四大发明",
                "text": "中国古代四大发明是造纸术、印刷术、火药和指南针。",
            }
        )
        with patch(
            "arena.ai.request_json",
            return_value={
                "targets": [
                    {
                        "key": "four_inventions",
                        "core_focus": "中国古代四大发明",
                        "source_quote": "中国古代四大发明是造纸术、印刷术、火药和指南针",
                        "concept_type": "group",
                        "group_items": ["造纸术", "印刷术", "火药", "指南针"],
                        "prompt": "中国古代四大发明是___、___、火药和指南针。",
                        "answers": ["造纸术", "印刷术"],
                        "explanation": "四大发明包括造纸术、印刷术、火药和指南针。",
                    }
                ]
            },
        ):
            group_target = content.plan_targets(group_item, llm=ai).targets[0]

        with patch(
            "arena.ai.request_json",
            return_value={
                "prompt": "中国古代四大发明是造纸术、印刷术、___和___。",
                "answers": ["火药", "指南针"],
                "explanation": "四大发明包括造纸术、印刷术、火药和指南针。",
            },
        ):
            g_rot, _ = content.render_card(
                group_item,
                group_target,
                previous=group_target.card["prompt"],
                llm=ai,
            )
        self.assertEqual(g_rot["answers"], ["火药", "指南针"])

        for bad_group_rot in (
            {
                "prompt": "中国古代四大发明包括___和___。",
                "answers": ["火药", "指南针"],
                "explanation": "缺少可见成员提示。",
            },
            {
                "prompt": "中国古代四大发明是造纸术、印刷术、___和___。",
                "answers": ["指南针", "火药"],
                "explanation": "槽位顺序颠倒。",
            },
            {
                "prompt": "古代科技成就有造纸术、印刷术、___和___。",
                "answers": ["地动仪", "火药"],
                "explanation": "越界成员。",
            },
        ):
            with patch("arena.ai.request_json", return_value=bad_group_rot):
                with self.assertRaises(ai.ModelError):
                    content.render_card(
                        group_item,
                        group_target,
                        previous=group_target.card["prompt"],
                        llm=ai,
                    )

        # Passage recitation refresh preserves anchored offsets, rejects moved blanks & unchanged prompt.
        poem = content.parse_item(
            {"type": "passage", "title": "诗", "text": "第一句。\n第二句。"}
        )
        line1 = content.plan_targets(poem).targets[0]
        with patch(
            "arena.ai.request_json",
            return_value={
                "prompt": "第一句。\n___。",
                "answers": ["第二句"],
                "explanation": "wrong target",
            },
        ):
            with self.assertRaises(ai.ModelError):
                content.render_card(poem, line1, previous=line1.card["prompt"], llm=ai)

        # Repeated-line recitation refresh rejects paraphrased wrong occurrence and unchanged prompt,
        # and accepts framing around the anchored masked excerpt.
        repeated = content.parse_item({"type": "passage", "text": "微风。\n微风。"})
        rep_line2 = content.plan_targets(repeated).targets[1]
        for bad_recite in (
            {
                "prompt": "请补全上句：___。\n下句是：微风。",
                "answers": ["微风"],
                "explanation": "paraphrased wrong occurrence",
            },
            {
                "prompt": rep_line2.card["prompt"],
                "answers": ["微风"],
                "explanation": "unchanged response",
            },
        ):
            with patch("arena.ai.request_json", return_value=bad_recite):
                with self.assertRaises(ai.ModelError):
                    content.render_card(
                        repeated, rep_line2, previous=rep_line2.card["prompt"], llm=ai
                    )

        with patch(
            "arena.ai.request_json",
            return_value={
                "prompt": "请根据前句背诵空缺处：\n微风。\n___。",
                "answers": ["微风"],
                "explanation": "第二句原文为「微风」。",
            },
        ) as mock_recite:
            p_card, _ = content.render_card(
                repeated, rep_line2, previous=rep_line2.card["prompt"], llm=ai
            )
        sent_recite = json.loads(mock_recite.call_args[0][1][1]["content"])
        self.assertEqual(sent_recite["anchored_prompt"], "微风。\n___。")
        self.assertEqual(p_card["answers"], ["微风"])
        self.assertIn("微风。\n___。", p_card["prompt"])
        self.assertNotEqual(p_card["prompt"], rep_line2.card["prompt"])

        # Trailing newline in passage text does not break anchored recitation refresh.
        trailing_nl = content.parse_item(
            {"type": "passage", "title": "诗", "text": "第一句。\n第二句。\n"}
        )
        nl_line2 = content.plan_targets(trailing_nl).targets[1]
        self.assertEqual(
            trailing_nl.text[nl_line2.spec["start"] : nl_line2.spec["end"]], "第二句"
        )
        with patch(
            "arena.ai.request_json",
            return_value={
                "prompt": "请补全下面的原文：\n第一句。\n___。\n",
                "answers": ["第二句"],
                "explanation": "第二句原文为「第二句」。",
            },
        ) as mock_nl:
            nl_card, _ = content.render_card(
                trailing_nl, nl_line2, previous=nl_line2.card["prompt"], llm=ai
            )
        sent_nl = json.loads(mock_nl.call_args[0][1][1]["content"])
        self.assertEqual(sent_nl["anchored_prompt"], "第一句。\n___。")
        self.assertEqual(nl_card["prompt"], "请补全下面的原文：\n第一句。\n___。")
        self.assertEqual(nl_card["answers"], ["第二句"])

        # Passage attribution rephrase binds work cue directly to labeled slots
        # (preventing work-swap via two-work comparison) and accepts periods like 战国 without 代.
        jingye = content.parse_item(
            {
                "type": "passage",
                "title": "静夜思",
                "text": "床前明月光，\n疑是地上霜。",
                "attribution": {"author": "李白", "period": "唐"},
            }
        )
        jingye_attr = content.plan_targets(jingye).targets[-1]
        for bad_order in (
            {
                "prompt": "《静夜思》的作者是___，他生活在___代。",
                "answers": ["唐", "李白"],
                "explanation": "inverted labels",
            },
            {
                "prompt": "《静夜思》的作者是{period}，他生活在{author}代。",
                "answers": ["唐", "李白"],
                "explanation": "labeled-but-inverted tokens",
            },
            {
                "prompt": "比较《静夜思》和《春晓》。请填写后者的信息：朝代/时期是___，作者是___。",
                "answers": ["唐", "李白"],
                "explanation": "swaps target work to 春晓",
            },
            {
                "prompt": "它创作于___代，作者是___。",
                "answers": ["唐", "李白"],
                "explanation": "missing work cue",
            },
            {
                "prompt": "它的朝代/时期是___，作者是___。",
                "answers": ["唐", "李白"],
                "explanation": "slots without work cue",
            },
        ):
            with patch("arena.ai.request_json", return_value=bad_order):
                with self.assertRaises(ai.ModelError):
                    content.render_card(
                        jingye, jingye_attr, previous=jingye_attr.card["prompt"], llm=ai
                    )

        with patch(
            "arena.ai.request_json",
            return_value={
                "prompt": "请回答下列古诗的出处信息：《静夜思》：朝代/时期是___，作者是___。",
                "answers": ["唐", "李白"],
                "explanation": "唐代李白。",
            },
        ) as mock_jy:
            jy_rephrased, _ = content.render_card(
                jingye, jingye_attr, previous=jingye_attr.card["prompt"], llm=ai
            )
        sent_jy = json.loads(mock_jy.call_args[0][1][1]["content"])
        self.assertEqual(sent_jy["anchored_stem"], "《静夜思》：朝代/时期是___，作者是___。")
        self.assertEqual(
            jy_rephrased["prompt"],
            "请回答下列古诗的出处信息：《静夜思》：朝代/时期是___，作者是___。",
        )
        self.assertEqual(jy_rephrased["answers"], ["唐", "李白"])

        # Period without "代" (e.g. 战国) works cleanly on both initial planning and refresh.
        quanxue = content.parse_item(
            {
                "type": "passage",
                "title": "劝学",
                "text": "君子曰：学不可以已。\n青，取之于蓝，而青于蓝。",
                "attribution": {"period": "战国"},
            }
        )
        qx_attr = content.plan_targets(quanxue).targets[-1]
        self.assertEqual(qx_attr.card["prompt"], "《劝学》创作于___。")
        self.assertEqual(qx_attr.card["answers"], ["战国"])
        with patch(
            "arena.ai.request_json",
            return_value={
                "prompt": "请回忆经典篇目：《劝学》创作于___。",
                "answers": ["战国"],
                "explanation": "《劝学》创作于战国。",
            },
        ):
            qx_refreshed, _ = content.render_card(
                quanxue, qx_attr, previous=qx_attr.card["prompt"], llm=ai
            )
        self.assertEqual(qx_refreshed["prompt"], "请回忆经典篇目：《劝学》创作于___。")
        self.assertEqual(qx_refreshed["answers"], ["战国"])

        attr_item = content.parse_item(
            {
                "type": "passage",
                "title": "论语",
                "text": "学而时习之，不亦说乎？\n有朋自远方来，不亦乐乎？",
                "attribution": {"source": "《论语》"},
            }
        )
        attr_target = content.plan_targets(attr_item).targets[-1]
        with patch(
            "arena.ai.request_json",
            return_value={
                "prompt": "请回忆经典名句：「学而时习之，不亦说乎」出自___。",
                "answers": ["《论语》"],
                "explanation": "出自《论语》。",
            },
        ):
            rephrased_attr, _ = content.render_card(
                attr_item, attr_target, previous=attr_target.card["prompt"], llm=ai
            )
        self.assertEqual(
            rephrased_attr["prompt"], "请回忆经典名句：「学而时习之，不亦说乎」出自___。"
        )
        self.assertEqual(rephrased_attr["answers"], ["《论语》"])
        self.assertNotIn("论语", rephrased_attr["prompt"])

        for bad_attr in (
            {
                "prompt": "《论语》出自___。",
                "answers": ["《论语》"],
                "explanation": "leaks answer",
            },
            {
                "prompt": "它出自___。",
                "answers": ["《论语》"],
                "explanation": "missing excerpt cue",
            },
            {
                "prompt": "「学而时习之，不亦说乎」的作者是___。",
                "answers": ["孔子"],
                "explanation": "changed field",
            },
        ):
            with patch("arena.ai.request_json", return_value=bad_attr):
                with self.assertRaises(ai.ModelError):
                    content.render_card(
                        attr_item, attr_target, previous=attr_target.card["prompt"], llm=ai
                    )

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

    @patch.dict(os.environ, {"VOICE_MODEL_KEY": "test", "CARD_MODEL_KEY": "test"})
    @patch("arena.ai.httpx.Client")
    def test_only_voice_accepts_bare_arrays_and_validates_grades(self, client):
        response = client.return_value.__enter__.return_value.post.return_value
        response.is_success = True
        policy = content.policy_for("classical", "open_qa")
        wav = _sample_wav()

        def reply(data):
            response.json.return_value = {
                "choices": [{"message": {"content": json.dumps(data)}}]
            }

        reply(["partial"])
        units, _ = ai.judge_audio(policy, {}, wav)
        self.assertEqual(units, ["partial"])
        with self.assertRaises(ai.ModelError):
            ai.request_json("card", [])

        for bad in ([], ["complete", "partial"], ["good"], [{"grade": "complete"}], "partial"):
            with self.subTest(bad=bad), self.assertRaises(ai.ModelError):
                reply(bad)
                ai.judge_audio(policy, {}, wav)

    def test_ai_judge_audio_open_qa_and_all_cloze_rubrics(self):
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
        open_inst = captured["messages"][0]["content"]
        self.assertIn('{"units":["incorrect"]}', open_inst)
        self.assertIn("all listed key_points", open_inst)
        self.assertIn("partial ONLY if the student retains the core meaning", open_inst)
        self.assertIn("misses the core meaning", open_inst)
        sent_payload = json.loads(captured["messages"][1]["content"][0]["text"])
        self.assertEqual(sent_payload["reference"], open_card["reference"])
        self.assertEqual(sent_payload["key_points"], open_card["key_points"])

        # Wrong-length or invalid verdicts raise ModelError for open_qa.
        for bad in ({"units": []}, {"units": ["complete", "complete"]}, {"units": ["good"]}):
            with patch("arena.ai.request_json", return_value=bad):
                with self.assertRaises(ai.ModelError):
                    ai.judge_audio(open_policy, open_card, wav)

        # Verbatim cloze rubric: verify original-order and homophone rules.
        verbatim_policy = content.policy_for("passage", "cloze")
        verbatim_card = {
            "format": "cloze",
            "prompt": "___，\n但悲不见九州同。",
            "answers": ["死去元知万事空"],
            "explanation": "原文。",
        }
        v_captured = {}

        def capture_verbatim(role, messages):
            v_captured["instruction"] = messages[0]["content"]
            return {"units": ["complete"]}

        with patch("arena.ai.request_json", side_effect=capture_verbatim):
            v_units, v_meta = ai.judge_audio(verbatim_policy, verbatim_card, wav)
        self.assertEqual(v_units, ["complete"])
        self.assertEqual(v_meta["judge_mode"], "verbatim")
        self.assertIn("original words in order", v_captured["instruction"])
        self.assertIn("homophones", v_captured["instruction"])
        self.assertIn("in original order", v_captured["instruction"])

        # Semantic cloze rubric with multi-blank card: verify rubric and distinct verdict order.
        sem_policy = content.policy_for("knowledge", "cloze")
        sem_card = {
            "format": "cloze",
            "prompt": "战国时期___修建的___灌溉了___。",
            "answers": ["李冰", "都江堰", "成都平原"],
            "explanation": "解析。",
        }
        s_captured = {}

        def capture_semantic(role, messages):
            s_captured["instruction"] = messages[0]["content"]
            return {"units": ["complete", "partial", "incorrect"]}

        with patch("arena.ai.request_json", side_effect=capture_semantic):
            s_units, s_meta = ai.judge_audio(sem_policy, sem_card, wav)
        self.assertEqual(s_units, ["complete", "partial", "incorrect"])
        self.assertEqual(s_meta["judge_mode"], "semantic_cloze")
        self.assertIn("equivalent meanings", s_captured["instruction"])
        self.assertIn("homophones", s_captured["instruction"])
        self.assertIn("in original order", s_captured["instruction"])

        # Exact-term cloze rubric with distinct per-blank verdicts and length enforcement.
        attr_policy = content.policy_for("passage", "cloze", dimension="attribution")
        attr_card = {
            "format": "cloze",
            "prompt": "《示儿》的作者是___代的___。",
            "answers": ["宋", "陆游"],
            "explanation": "宋代陆游。",
        }
        with patch(
            "arena.ai.request_json", return_value={"units": ["incorrect", "complete"]}
        ):
            units2, meta2 = ai.judge_audio(attr_policy, attr_card, wav)
        self.assertEqual(units2, ["incorrect", "complete"])
        self.assertEqual(meta2["judge_mode"], "exact_term")

        with patch("arena.ai.request_json", return_value={"units": ["complete"]}):
            with self.assertRaises(ai.ModelError):
                ai.judge_audio(attr_policy, attr_card, wav)
