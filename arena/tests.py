import hashlib
import io
import json
import random
import sqlite3
import subprocess
import sys
import tempfile
import wave
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta
import os
import re
from pathlib import Path
import unittest
from unittest.mock import patch

import yaml
from django.contrib.auth.models import User
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import IntegrityError, connections, transaction
from django.db.migrations.executor import MigrationExecutor
from django.test import Client, SimpleTestCase, TestCase, override_settings
from django.utils import timezone
from fsrs import Card as Memory
from fsrs import Rating, Scheduler

from . import ai, catalog, common, content, jobs, selection
from .duels import advance, grade_submission, maintain_rooms
from .feedback import REASON_CATEGORY
from .models import (
    Card,
    Collection,
    Duel,
    Feedback,
    Item,
    Job,
    Progress,
    Review,
    Round,
    Study,
    Submission,
    Target,
    ensure_default_target,
    Ticket,
)
from .practice import grade

CONTENT = {
    "prompt": "Water forms from ___ and ___.",
    "answers": ["hydrogen", "oxygen"],
    "explanation": "Both elements form water.",
}


def judge_ok(units, kind="knowledge", mode="semantic_cloze"):
    return (list(units), {"voice_model": "test-voice-model", "kind": kind, "judge_mode": mode})


def post(client, path, body):
    return client.post("/api/" + path, data=body, content_type="application/json")


def wav_file():
    buf = io.BytesIO()
    with wave.open(buf, "wb") as f:
        f.setparams((1, 2, 16000, 0, "NONE", ""))
        f.writeframes(bytes(3200))
    return SimpleUploadedFile("answer.wav", buf.getvalue(), "audio/wav")


class ArenaTests(TestCase):
    def setUp(self):
        self.admin, self.a, self.b = [
            User.objects.create_user(n, first_name=n, is_staff=n == "Admin")
            for n in ("Admin", "Alice", "Bea")
        ]
        self.ca, self.cb, self.staff = Client(), Client(), Client()
        for c, u in [(self.ca, self.a), (self.cb, self.b), (self.staff, self.admin)]:
            c.force_login(u)
        self.collection = Collection.objects.create(name="Science", tags=["Chemistry"])
        self.item = Item.objects.create(
            collection=self.collection,
            kind="knowledge",
            text="Hydrogen and oxygen form water.",
        )
        self.card = Card.objects.create(target=ensure_default_target(self.item), content=CONTENT)
        self.scope = {"collections": [self.collection.pk]}

    def test_import_authority_csv_atomicity_and_duplicate(self):
        rows = {
            "collection": self.collection.pk,
            "items": [{"type": "passage", "text": "Line one\nLine two"}],
        }
        self.assertEqual(post(self.ca, "admin/import", rows).status_code, 403)
        self.assertEqual(
            post(self.staff, "admin/import", rows).json(),
            {
                "added": 1,
                "updated": 0,
                "skipped": 0,
                "targets_added": 2,
                "targets_updated": 0,
                "targets_archived": 0,
            },
        )
        self.assertEqual(
            post(self.staff, "admin/import", rows).json(),
            {
                "added": 0,
                "updated": 0,
                "skipped": 1,
                "targets_added": 0,
                "targets_updated": 0,
                "targets_archived": 0,
            },
        )
        rows["items"] = [
            {"type": "knowledge", "text": "new"},
            {"type": "bad", "text": "oops"},
        ]
        self.assertEqual(post(self.staff, "admin/import", rows).status_code, 400)
        self.assertFalse(Item.objects.filter(text="new").exists())
        data = b'type,title,text\npassage,Test,"Line 1\nLine 2"\n'
        r = self.staff.post(
            "/api/admin/import",
            {
                "collection": self.collection.pk,
                "file": SimpleUploadedFile("items.csv", data),
            },
        )
        self.assertEqual(r.json()["added"], 1)
        self.assertEqual(r.json()["targets_added"], 2)
        self.assertTrue(
            Item.objects.filter(text="Line 1\nLine 2", title="Test").exists()
        )
        # Passages are planned and rendered synchronously with 0 LLM jobs.
        self.assertEqual(Job.objects.count(), 0)
        self.assertEqual(
            Card.objects.filter(target__item__kind="passage", active=True).count(), 4
        )
        self.assertNotIn(
            "card", self.ca.get("/api/library?manage=1").json()["items"][0]
        )

    def test_multiline_passage_preserves_source_spacing(self):
        text = "  First line\n\n    Second line\n"
        response = post(
            self.staff,
            "admin/import",
            {
                "collection": self.collection.id,
                "items": [{"type": "passage", "text": text}],
            },
        )
        self.assertEqual(response.json()["added"], 1)
        self.assertTrue(Item.objects.filter(text=text).exists())

    @patch.dict("os.environ", {"ARENA_IMPORT_TOKEN": "test-secret"})
    def test_external_import_token(self):
        data = {
            "collection": self.collection.pk,
            "items": [{"type": "knowledge", "text": "new item"}],
        }
        c = Client(enforce_csrf_checks=True)
        self.assertEqual(post(c, "v1/items/import", data).status_code, 403)
        r = c.post(
            "/api/v1/items/import",
            data,
            content_type="application/json",
            HTTP_AUTHORIZATION="Bearer test-secret",
        )
        self.assertEqual(
            r.json(),
            {
                "added": 1,
                "updated": 0,
                "skipped": 0,
                "targets_added": 0,
                "targets_updated": 0,
                "targets_archived": 0,
            },
        )
        self.assertTrue(
            Job.objects.filter(kind="decompose", item__text="new item").exists()
        )

    def test_generation_preserves_old_card_on_failure_and_superseded_job(self):
        self.assertEqual(
            post(
                self.staff, "admin/item", {"action": "refresh", "id": self.item.id}
            ).status_code,
            200,
        )
        with patch(
            "arena.ai.render_target_card", side_effect=ai.ModelError("Unavailable")
        ):
            jobs.work_one()
        self.card.refresh_from_db()
        self.assertTrue(self.card.active)
        post(self.staff, "admin/item", {"action": "refresh", "id": self.item.id})
        Job.objects.update(available=timezone.now())
        refreshed = {
            "format": "cloze",
            "prompt": "Combining ___ and ___ produces water.",
            "answers": ["hydrogen", "oxygen"],
            "explanation": "Both elements form water.",
        }
        with patch(
            "arena.ai.render_target_card", return_value=(refreshed, {"card_model": "t"})
        ):
            jobs.work_one()
            jobs.work_one()
        self.assertEqual(Job.objects.filter(state="obsolete").count(), 1)
        self.assertEqual(Card.objects.filter(active=True).count(), 1)
        self.assertEqual(Card.objects.filter(target__item=self.item).count(), 2)
        self.assertEqual(self.ca.get("/api/home").json()["collections"][0]["total"], 1)

    def test_refresh_cards_command_guardrails_dry_run_and_filtering(self):
        other = Collection.objects.create(name="Geography")
        geo_item = Item.objects.create(
            collection=other,
            kind="knowledge",
            title="澳大利亚的首都",
            text="澳大利亚的首都是堪培拉。",
        )
        geo_card = Card.objects.create(target=ensure_default_target(geo_item), content=CONTENT)
        archived_item = Item.objects.create(
            collection=other,
            kind="knowledge",
            text="已归档知识点。",
            archived=True,
        )
        passage_item = Item.objects.create(
            collection=self.collection,
            kind="passage",
            title="早发白帝城",
            text="两岸猿声啼不住，\n轻舟已过万重山。",
        )
        Card.objects.create(target=ensure_default_target(passage_item), content=CONTENT)

        with self.assertRaises(CommandError):
            call_command("refresh_cards")
        with self.assertRaises(CommandError):
            call_command("refresh_cards", "--all", "--collection", "Science")
        with self.assertRaises(CommandError):
            call_command("refresh_cards", "--collection", "NoSuchCollection")
        with self.assertRaises(CommandError):
            call_command("refresh_cards", "--item", "999999")
        with self.assertRaises(CommandError):
            call_command("refresh_cards", "--item", str(archived_item.id))

        dry_out = io.StringIO()
        call_command("refresh_cards", "--dry-run", "--all", stdout=dry_out)
        dry_text = dry_out.getvalue()
        self.assertIn("Dry run: 2 item(s) would be queued for refresh.", dry_text)
        self.assertIn(f"#{self.item.id} [knowledge] Science:", dry_text)
        self.assertIn(f"#{geo_item.id} [knowledge] Geography: 澳大利亚的首都", dry_text)
        self.assertNotIn(str(archived_item.id), dry_text)
        self.assertNotIn(str(passage_item.id), dry_text)
        self.assertEqual(Job.objects.count(), 0)
        self.item.refresh_from_db()
        self.assertEqual(self.item.revision, 1)

        # Filtering by exact collection name, collection ID, and specific item ID.
        out = io.StringIO()
        call_command("refresh_cards", "--collection", "Geography", stdout=out)
        self.assertIn("Queued 1 refresh job(s).", out.getvalue())
        geo_item.refresh_from_db()
        self.assertEqual(geo_item.revision, 2)
        self.assertEqual(Job.objects.filter(item=geo_item, revision=2).count(), 1)
        self.assertEqual(Job.objects.filter(item=self.item).count(), 0)
        geo_card.refresh_from_db()
        self.assertTrue(geo_card.active)

        # A subsequent --all run supersedes the earlier queued job for geo_item and keeps old cards active until generated.
        Progress.objects.create(
            user=self.a, target=ensure_default_target(geo_item), memory={"s": 1}, due=timezone.now()
        )
        out_all = io.StringIO()
        call_command("refresh_cards", "--all", stdout=out_all)
        self.assertIn("Queued 2 refresh job(s).", out_all.getvalue())
        self.item.refresh_from_db()
        geo_item.refresh_from_db()
        self.assertEqual(self.item.revision, 2)
        self.assertEqual(geo_item.revision, 3)

        new_content = {
            "format": "cloze",
            "prompt": "澳大利亚的首都是___。",
            "answers": ["堪培拉"],
            "explanation": "堪培拉是澳大利亚的首都。",
        }
        with patch(
            "arena.ai.render_target_card",
            return_value=(new_content, {"card_model": "test"}),
        ):
            while jobs.work_one():
                pass

        self.assertEqual(Job.objects.filter(state="obsolete").count(), 1)
        self.assertEqual(Job.objects.filter(state="done").count(), 2)
        geo_card.refresh_from_db()
        self.assertFalse(geo_card.active)
        self.assertEqual(
            Card.objects.get(target__item=geo_item, active=True).content, new_content
        )
        self.assertEqual(Progress.objects.filter(user=self.a, target__item=geo_item).count(), 1)

        # --kind all includes passage items while still skipping archived items, and --collection ID + --item work.
        out_mixed = io.StringIO()
        call_command(
            "refresh_cards",
            "--collection",
            str(self.collection.id),
            "--kind",
            "all",
            stdout=out_mixed,
        )
        self.assertIn("Queued 2 refresh job(s).", out_mixed.getvalue())
        passage_item.refresh_from_db()
        self.assertEqual(passage_item.revision, 2)

        out_single = io.StringIO()
        call_command("refresh_cards", "--item", str(self.item.id), stdout=out_single)
        self.assertIn("Queued 1 refresh job(s).", out_single.getvalue())
        self.item.refresh_from_db()
        self.assertEqual(self.item.revision, 4)

        # Reject ambiguous --collection values that match one row by ID and another row by exact name.
        colliding = Collection.objects.create(name=str(self.collection.id))
        colliding_item = Item.objects.create(
            collection=colliding,
            kind="knowledge",
            text="命名与主知识集 ID 冲突的条目。",
        )
        jobs_before = Job.objects.count()
        with self.assertRaises(CommandError) as exc:
            call_command("refresh_cards", "--collection", str(self.collection.id))
        self.assertIn("--item", str(exc.exception))
        self.item.refresh_from_db()
        colliding_item.refresh_from_db()
        self.assertEqual(self.item.revision, 4)
        self.assertEqual(colliding_item.revision, 1)
        self.assertEqual(Job.objects.count(), jobs_before)

        # Accept numeric --collection selectors when ID and exact name point to the same collection.
        same = Collection.objects.create(name="pending")
        same.name = str(same.id)
        same.save(update_fields=["name"])
        same_item = Item.objects.create(
            collection=same,
            kind="knowledge",
            text="编号与名称同指一行的条目。",
        )
        same_out = io.StringIO()
        call_command(
            "refresh_cards", "--collection", str(same.id), "--dry-run", stdout=same_out
        )
        self.assertIn(f"#{same_item.id} [knowledge] {same.id}:", same_out.getvalue())
        self.assertIn("Dry run: 1 item(s) would be queued for refresh.", same_out.getvalue())

    @patch("arena.ai.request_json")
    def test_passage_reconstruction_and_model_validation(self, mock):
        source = {
            "type": "passage",
            "text": "两岸猿声啼不住，\n轻舟已过万重山。",
            "title": "早发白帝城",
        }
        mock.return_value = {
            "answers": ["轻舟已过万重山"],
            "explanation": "The final line.",
        }
        card = ai.generate(source)
        self.assertEqual(card["prompt"], "两岸猿声啼不住，\n___。")
        mock.return_value = {"answers": ["千重山"], "explanation": "wrong source"}
        with self.assertRaises(ai.ModelError):
            ai.generate(source)
        mock.return_value = {"units": ["complete"]}
        with self.assertRaises(ai.ModelError):
            ai.judge("knowledge", CONTENT, b"example")

    @patch("arena.ai.request_json")
    def test_judge_prompt_accepts_homophones_for_knowledge_and_passage(self, mock):
        mock.return_value = {"units": ["complete", "complete"]}
        self.assertEqual(ai.judge("knowledge", CONTENT, b"wav-k"), ["complete", "complete"])
        role, messages = mock.call_args.args
        self.assertEqual(role, "voice")
        knowledge_system = messages[0]["content"]
        self.assertIn("acoustically indistinguishable homophones", knowledge_system)
        self.assertIn("even when a specific term is tested", knowledge_system)
        self.assertIn("different-sounding wrong terms as incorrect", knowledge_system)
        self.assertIn(
            "Accept equivalent meanings in any language unless a specific term or language is tested",
            knowledge_system,
        )
        self.assertIn("Accept whole sentences", knowledge_system)
        self.assertIn("implied printed units", knowledge_system)
        self.assertIn("named blank positions", knowledge_system)
        self.assertIn("unordered interchangeable list members", knowledge_system)
        self.assertIn("Otherwise match by order", knowledge_system)
        self.assertIn("Missing essential detail may be partial", knowledge_system)
        self.assertIn("most important core part or meaning", knowledge_system)
        self.assertIn("omitting only unimportant details", knowledge_system)
        self.assertIn("wrong or missing core answers are incorrect", knowledge_system)
        self.assertIn("A missing or silent answer is incorrect", knowledge_system)
        self.assertNotIn("Require the original words in order", knowledge_system)

        passage_card = {
            "prompt": "两岸猿声啼不住，\n___。",
            "answers": ["轻舟已过万重山"],
            "explanation": "出自李白《早发白帝城》。",
        }
        mock.return_value = {"units": ["complete"]}
        self.assertEqual(ai.judge("passage", passage_card, b"wav-p"), ["complete"])
        passage_system = mock.call_args.args[1][0]["content"]
        self.assertIn("Require the original words in order", passage_system)
        self.assertIn("Ignore pauses and punctuation", passage_system)
        self.assertIn("accept acoustically indistinguishable homophones", passage_system)
        self.assertIn("A missing or silent answer is incorrect", passage_system)
        self.assertNotIn("Accept equivalent meanings", passage_system)

        mock.return_value = {"units": ["ungraded"]}
        with self.assertRaises(ai.ModelError):
            ai.judge("passage", passage_card, b"wav-p")

    @patch("arena.ai.request_json")
    def test_knowledge_validation_blank_limit_and_planning_field_stripping(self, mock):
        source = {
            "type": "knowledge",
            "title": "六书",
            "text": "六书是象形、指事、会意、形声、转注、假借。",
        }
        for count, expected in (
            (
                1,
                {
                    "prompt": "东汉许慎在《___》中系统阐释了六书。",
                    "answers": ["说文解字"],
                    "explanation": "许慎著《说文解字》。",
                },
            ),
            (
                2,
                {
                    "prompt": "六书中的两种构字法是象形、___、会意、___、转注和假借。",
                    "answers": ["指事", "形声"],
                    "explanation": "六书包含指事与形声。",
                },
            ),
            (
                3,
                {
                    "prompt": "六书包括象形、指事、会意、___、___、___。",
                    "answers": ["形声", "转注", "假借"],
                    "explanation": "六书后三类。",
                },
            ),
        ):
            mock.return_value = {
                "concept_type": "single" if count == 1 else "group",
                "core_focus": "六书",
                "ignored_examples": [],
                **expected,
            }
            card = ai.generate(source)
            self.assertEqual(card, expected)

        sent_user = json.loads(mock.call_args[0][1][1]["content"])
        self.assertIn("selection_offset", sent_user)
        self.assertIn("Grades 5–7", mock.call_args[0][1][0]["content"])

        for bad_card in (
            {
                "prompt": "没有空位的题目。",
                "answers": [],
                "explanation": "零空",
            },
            {
                "prompt": "___、___、___、___。",
                "answers": ["象形", "指事", "会意", "形声"],
                "explanation": "太多空",
            },
        ):
            mock.return_value = bad_card
            with self.assertRaises(ai.ModelError):
                ai.generate(source)

    def test_card_request_reasoning_effort_defaults_and_overrides(self):
        fake_response = type(
            "Resp",
            (),
            {
                "is_success": True,
                "json": lambda self: {
                    "choices": [
                        {
                            "message": {
                                "content": '{"prompt": "A ___", "answers": ["B"], "explanation": "C"}'
                            }
                        }
                    ]
                },
            },
        )()

        def capture_payload(env_updates, role="card"):
            env = {
                "MINIMAX_API_KEY": "card-key",
                "STEPFUN_API_KEY": "voice-key",
                **env_updates,
            }
            with (
                patch.dict(os.environ, env, clear=True),
                patch("arena.ai.httpx.Client") as mock_client,
            ):
                post_fn = mock_client.return_value.__enter__.return_value.post
                post_fn.return_value = fake_response
                ai.request_json(role, [{"role": "user", "content": "hi"}])
                return post_fn.call_args.kwargs["json"]

        self.assertEqual(capture_payload({})["reasoning_effort"], "max")
        self.assertEqual(
            capture_payload({"CARD_REASONING_EFFORT": "high"})["reasoning_effort"],
            "high",
        )
        self.assertNotIn(
            "reasoning_effort", capture_payload({"CARD_REASONING_EFFORT": ""})
        )
        self.assertNotIn(
            "reasoning_effort",
            capture_payload({"CARD_REASONING_EFFORT": "max"}, role="voice"),
        )

        # Loading .env.example as defaults with a custom non-MiniMax provider must not force reasoning_effort.
        env_example = {}
        for line in (Path(__file__).resolve().parent.parent / ".env.example").read_text(
            encoding="utf-8"
        ).splitlines():
            stripped = line.strip()
            if stripped and not stripped.startswith("#") and "=" in stripped:
                k, v = stripped.split("=", 1)
                env_example[k.strip()] = v.strip()
        self.assertNotIn("CARD_REASONING_EFFORT", env_example)
        self.assertNotIn(
            "reasoning_effort",
            capture_payload(
                {
                    **env_example,
                    "MINIMAX_API_KEY": "card-key",
                    "CARD_MODEL": "gpt-4o-mini",
                    "CARD_MODEL_URL": "https://api.example.com/v1/chat/completions",
                }
            ),
        )

    def test_study_card_refresh_passes_previous_prompt_and_duel_queues_no_job(self):
        Job.objects.create(item=self.item, revision=self.item.revision)
        refreshed = {
            "format": "cloze",
            "prompt": "Water is made of ___ and ___.",
            "answers": ["hydrogen", "oxygen"],
            "explanation": "Both elements form water.",
        }
        with patch(
            "arena.ai.render_target_card",
            return_value=(refreshed, {"card_model": "test"}),
        ) as gen_study:
            self.assertTrue(jobs.work_one())
        self.assertEqual(
            gen_study.call_args.kwargs, {"previous": self.card.content["prompt"]}
        )

        pk = post(
            self.ca,
            "arena/enter",
            {**self.scope, "mode": "invite", "player": self.b.pk, "size": 1},
        ).json()["room"]
        post(self.cb, f"arena/{pk}/act", {"action": "accept"})
        duel = Duel.objects.get(pk=pk)
        self.assertEqual(duel.state, "ready")
        self.assertFalse(Job.objects.filter(state__in=["queued", "running"]).exists())
        self.assertFalse(Job.objects.filter(kind="duel").exists())
        turn = duel.rounds.get()
        self.assertEqual(turn.content, refreshed)

    def study(self):
        return post(self.ca, "study/start", self.scope).json()

    def act(self, s, action):
        return post(
            self.ca,
            "study/act",
            {"id": s["id"], "position": s["position"], "action": action},
        )

    def test_skip_forgot_refresh_and_due_priority(self):
        s = self.study()
        self.assertNotIn("answers", s)
        skipped = self.act(s, "skip").json()
        self.assertTrue(skipped["done"])
        self.assertEqual(skipped["skips"], 1)
        self.assertFalse(Progress.objects.exists())
        self.assertFalse(Review.objects.exists())
        s = self.study()
        self.assertEqual(self.act(s, "forgot").json()["back"]["grade"], "A")
        self.act(s, "forgot")
        self.assertEqual(Review.objects.count(), 1)
        p = Progress.objects.get()
        p.due = timezone.now() - timedelta(minutes=1)
        p.save()
        self.card.active = False
        self.card.save()
        replacement = Card.objects.create(
            target=ensure_default_target(self.item), content={**CONTENT, "prompt": "Fresh ___ and ___."}
        )
        newer = Item.objects.create(
            collection=self.collection, text="New", kind="knowledge"
        )
        Card.objects.create(target=ensure_default_target(newer), content=CONTENT)
        self.assertEqual(
            post(self.ca, "study/start", {**self.scope, "count": 1}).json()["prompt"],
            replacement.content["prompt"],
        )
        self.assertEqual(Progress.objects.count(), 1)
        self.assertEqual(self.study()["total"], 2)

    def test_study_hides_title_on_front_and_reveals_on_back(self):
        self.item.title = "Water formula"
        self.item.save(update_fields=["title"])
        poetry = Collection.objects.create(name="Poetry")
        poem = Item.objects.create(
            collection=poetry,
            kind="passage",
            title="早发白帝城",
            text="两岸猿声啼不住，\n轻舟已过万重山。",
        )
        poem_content = {
            "prompt": "两岸猿声啼不住，\n___。",
            "answers": ["轻舟已过万重山"],
            "explanation": "出自李白《早发白帝城》。",
        }
        Card.objects.create(target=ensure_default_target(poem), content=poem_content)
        untitled = Item.objects.create(
            collection=self.collection,
            kind="knowledge",
            title="",
            text="No title item.",
        )
        untitled_content = {
            "prompt": "No title ___ here.",
            "answers": ["clue"],
            "explanation": "Untitled card.",
        }
        Card.objects.create(target=ensure_default_target(untitled), content=untitled_content)

        expected_by_prompt = {
            CONTENT["prompt"]: ("Science", "knowledge", "Water formula"),
            poem_content["prompt"]: ("Poetry", "passage", "早发白帝城"),
            untitled_content["prompt"]: ("Science", "knowledge", ""),
        }
        scope_payload = {"collections": [self.collection.pk, poetry.pk]}

        def assert_front(snapshot):
            collection, kind, _title = expected_by_prompt[snapshot["prompt"]]
            self.assertEqual(snapshot["collection"], collection)
            self.assertEqual(snapshot["type"], kind)
            self.assertIsNone(snapshot["back"])
            self.assertNotIn("title", snapshot)

        def assert_back(snapshot, expected_title):
            self.assertIsNotNone(snapshot["back"])
            self.assertEqual(snapshot["title"], expected_title)

        # Skipping before any grading uses fresh items and verifies full front parity + advance.
        skip_state = post(self.ca, "study/start", scope_payload).json()
        self.assertEqual(skip_state["total"], 3)
        assert_front(skip_state)
        saw_titled_skip_dest = False
        for expected_pos in (1, 2):
            prev_prompt = skip_state["prompt"]
            skip_state = self.act(skip_state, "skip").json()
            self.assertFalse(skip_state.get("done", False))
            self.assertEqual(skip_state["position"], expected_pos)
            self.assertNotEqual(skip_state["prompt"], prev_prompt)
            assert_front(skip_state)
            assert_front(self.ca.get("/api/study/current").json())
            if expected_by_prompt[skip_state["prompt"]][2]:
                saw_titled_skip_dest = True
                break
        self.assertTrue(saw_titled_skip_dest)

        # Start a fresh session and check Speak (always on a titled item) + Forgot + reload.
        card_state = post(self.ca, "study/start", scope_payload).json()
        self.assertEqual(card_state["total"], 3)
        spoke_prompts = set()
        forgot_prompts = set()
        for idx in range(3):
            if idx > 0:
                card_state = self.act(card_state, "next").json()
            assert_front(card_state)
            assert_front(self.ca.get("/api/study/current").json())

            prompt = card_state["prompt"]
            expected_title = expected_by_prompt[prompt][2]
            if prompt == CONTENT["prompt"]:
                with patch(
                    "arena.ai.judge_audio",
                    return_value=judge_ok(["complete", "complete"]),
                ):
                    flipped = self.ca.post(
                        "/api/study/act",
                        {
                            "id": card_state["id"],
                            "position": card_state["position"],
                            "action": "speak",
                            "elapsed": 5000,
                            "audio": wav_file(),
                        },
                    ).json()
                spoke_prompts.add(prompt)
            else:
                flipped = self.act(card_state, "forgot").json()
                forgot_prompts.add(prompt)

            assert_back(flipped, expected_title)
            assert_back(self.ca.get("/api/study/current").json(), expected_title)
            card_state = flipped

        self.assertEqual(spoke_prompts, {CONTENT["prompt"]})
        self.assertEqual(
            forgot_prompts, {poem_content["prompt"], untitled_content["prompt"]}
        )

    def test_study_count_sampling_shuffle_and_validation(self):
        items = [
            Item.objects.create(
                collection=self.collection, text=f"Fresh {i}", kind="knowledge"
            )
            for i in range(24)
        ]
        cards = [self.card] + [
            Card.objects.create(target=ensure_default_target(i), content=CONTENT) for i in items
        ]
        all_ids = {c.id for c in cards}

        # Default count caps a 25-card pool at 20 unique cards.
        self.assertEqual(self.study()["total"], 20)
        picked = Study.objects.get(user=self.a).cards
        self.assertEqual(len(picked), len(set(picked)))
        self.assertTrue(set(picked) <= all_ids)

        # A count above the eligible pool returns every eligible card.
        self.assertEqual(
            post(self.ca, "study/start", {**self.scope, "count": 100}).json()["total"],
            25,
        )

        # Malformed or out-of-range counts are rejected and leave the
        # previous session intact.
        kept = Study.objects.get(user=self.a).cards
        for bad in (0, 101, None, "abc", True, ""):
            r = post(self.ca, "study/start", {**self.scope, "count": bad})
            self.assertEqual(r.status_code, 400)
            self.assertEqual(r.json()["error"], "Invalid question count.")
            self.assertEqual(Study.objects.get(user=self.a).cards, kept)

        # Reviewed cards that are not yet due again are never picked.
        Progress.objects.create(
            user=self.a, target=ensure_default_target(self.item), memory={}, due=timezone.now() + timedelta(days=1)
        )
        self.assertEqual(
            post(self.ca, "study/start", {**self.scope, "count": 100}).json()["total"],
            24,
        )
        self.assertNotIn(self.card.id, Study.objects.get(user=self.a).cards)

        # Due timestamps run opposite to card IDs, so earliest-due selection
        # cannot be satisfied by picking lower IDs first.
        Progress.objects.all().delete()
        for i, card in enumerate(cards):
            Progress.objects.create(
                user=self.a,
                target=card.target,
                memory={},
                due=timezone.now() - timedelta(minutes=i + 1),
            )
        due_ids = [c.id for c in reversed(cards)]  # earliest due first

        # With the final shuffle disabled, requesting fewer cards than there
        # are due proves that only the earliest-due ones are capped in, by due
        # time rather than ID.
        with patch("arena.selection.random.shuffle", lambda picked: None):
            response = post(self.ca, "study/start", {**self.scope, "count": 5})
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json()["total"], 5)
            self.assertEqual(Study.objects.get(user=self.a).cards, due_ids[:5])

        # Mixed due + fresh selection: due items fill first, fresh items fill
        # the remainder via shuffled round-robin buckets, and the final list
        # is shuffled. Reversing active_items picks from opposite ends of the
        # fresh pool.
        Progress.objects.filter(target_id__in=[c.target_id for c in cards[20:]]).delete()
        fresh_ids = sorted(c.id for c in cards[20:])
        for reverse_shuffle, expected_tail in (
            (False, fresh_ids[:2]),
            (True, list(reversed(fresh_ids))[:2]),
        ):
            def fake_shuffle(seq, rev=reverse_shuffle):
                if rev:
                    seq.reverse()

            with patch("arena.selection.random.shuffle", fake_shuffle):
                response = post(self.ca, "study/start", {**self.scope, "count": 22})
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.json()["total"], 22)
                expected = due_ids[5:] + expected_tail
                if reverse_shuffle:
                    expected.reverse()
                self.assertEqual(Study.objects.get(user=self.a).cards, expected)

    @patch(
        "arena.ai.judge_audio",
        side_effect=[ai.ModelError("unavailable"), judge_ok(["partial", "complete"])],
    )
    def test_study_failure_can_retry_without_review(self, mock):
        s = self.study()

        def speak():
            return self.ca.post(
                "/api/study/act",
                {
                    "id": s["id"],
                    "position": 0,
                    "action": "speak",
                    "elapsed": 15000,
                    "audio": wav_file(),
                },
            )

        self.assertEqual(speak().status_code, 503)
        self.assertFalse(Review.objects.exists())
        self.assertEqual(speak().json()["back"]["grade"], "C")
        self.assertEqual(self.ca.get("/api/home").json()["accuracy"], 0)
        cloze_policy = content.policy_for("knowledge", "cloze")
        self.assertEqual(
            [grade(cloze_policy, CONTENT, ["complete"] * 2, n) for n in (15000, 15001)],
            ["E", "D"],
        )
        self.assertEqual(grade(cloze_policy, CONTENT, ["partial", "incorrect"], 1), "B")

    def round(self):
        r = post(
            self.ca,
            "arena/enter",
            {**self.scope, "mode": "invite", "player": self.b.pk, "size": 1},
        )
        pk = r.json()["room"]
        self.assertEqual(
            post(self.ca, f"arena/{pk}/act", {"action": "accept"}).status_code, 409
        )
        post(self.cb, f"arena/{pk}/act", {"action": "accept"})
        self.assertEqual(Duel.objects.get(pk=pk).state, "ready")
        self.assertFalse(Job.objects.exists())
        for c in (self.ca, self.cb):
            post(c, f"arena/{pk}/act", {"action": "ready"})
        self.assertNotIn("prompt", self.ca.get(f"/api/arena/{pk}").json())
        Duel.objects.filter(pk=pk).update(clock=timezone.now() - timedelta(seconds=1))
        return pk

    def submissions(self, pk):
        result = []
        for client in (self.ca, self.cb):
            response = post(
                client,
                f"arena/{pk}/act",
                {
                    "number": 1,
                    "action": "stop",
                    "digest": hashlib.sha256(wav_file().read()).hexdigest(),
                },
            )
            result.append(response.json()["submission"])
        return result

    def settle(self, pk):
        Duel.objects.filter(pk=pk).update(clock=timezone.now() - timedelta(seconds=1))
        return self.ca.get(f"/api/arena/{pk}").json()

    @patch("arena.ai.judge_audio", return_value=judge_ok(["complete", "complete"]))
    def test_reverse_grading_order_single_medal(self, mock):
        pk = self.round()
        outsider = self.staff.get(f"/api/arena/{pk}")
        self.assertEqual(outsider.status_code, 404)
        first, second = self.submissions(pk)
        r = self.cb.post(
            f"/api/arena/{pk}/audio", {"submission": second, "audio": wav_file()}
        ).json()
        self.assertEqual(r["state"], "playing")
        self.assertNotIn("back", r)
        r = self.ca.post(
            f"/api/arena/{pk}/audio", {"submission": first, "audio": wav_file()}
        ).json()
        self.assertEqual((r["state"], r["point"]), ("reveal", self.a.pk))
        self.assertEqual(self.settle(pk)["winner"], self.a.pk)
        self.assertEqual(self.settle(pk)["winner"], self.a.pk)
        self.assertEqual(self.a.medals.count(), 1)
        self.assertFalse(Progress.objects.exists())
        self.assertEqual(
            self.ca.get("/api/leaderboard").json()["players"][0]["medals"], 1
        )

    def test_finished_recording_cannot_be_replaced(self):
        pk = self.round()
        receipt = post(
            self.ca,
            f"arena/{pk}/act",
            {"number": 1, "action": "stop", "digest": "0" * 64},
        ).json()
        with patch("arena.ai.judge_audio") as model:
            result = self.ca.post(
                f"/api/arena/{pk}/audio",
                {"submission": receipt["submission"], "audio": wav_file()},
            )
            self.assertEqual(result.status_code, 409)
            model.assert_not_called()

    def test_unattended_match_settles_on_worker(self):
        pk = self.round()
        Duel.objects.filter(pk=pk).update(clock=timezone.now() - timedelta(minutes=2))
        maintain_rooms()
        self.assertEqual(Duel.objects.get(pk=pk).state, "finished")
        self.assertFalse(Duel.objects.filter(pk=pk, winner__isnull=False).exists())

    def test_later_correct_and_both_incorrect(self):
        for statuses, winner in [
            (("incorrect", "correct"), self.b.pk),
            (("incorrect", "incorrect"), None),
            (("error", "correct"), None),
        ]:
            pk = self.round()
            for sub, st in zip(self.submissions(pk), statuses):
                Submission.objects.filter(pk=sub).update(status=st)
            r = self.ca.get(f"/api/arena/{pk}").json()
            self.assertEqual(r["point"], winner)
            final = self.settle(pk)
            self.assertEqual(
                final["state"], "cancelled" if statuses[0] == "error" else "finished"
            )

    def test_duel_soft_partial_grading_and_three_second_penalty(self):
        # Unit checks on blank aggregation across 1/2/3 blanks for knowledge vs passage.
        for kind, units, expected in [
            ("knowledge", ["complete", "complete"], "correct"),
            ("knowledge", ["partial"], "partial"),
            ("knowledge", ["complete", "partial"], "partial"),
            ("knowledge", ["partial", "partial"], "partial"),
            ("knowledge", ["complete", "partial", "complete"], "partial"),
            ("knowledge", ["complete", "incorrect"], "incorrect"),
            ("knowledge", ["partial", "incorrect"], "incorrect"),
            ("knowledge", ["complete", "complete", "incorrect"], "incorrect"),
            ("knowledge", [], "error"),
            ("passage", ["complete"], "correct"),
            ("passage", ["partial"], "incorrect"),
            ("passage", ["incorrect"], "incorrect"),
        ]:
            self.assertEqual(
                grade_submission(content.policy_for(kind, "cloze"), units), expected
            )

        # Passage rounds do not accept partial answers in duels.
        poem_col = Collection.objects.create(name="Poetry")
        poem = Item.objects.create(
            collection=poem_col,
            kind="passage",
            title="早发白帝城",
            text="两岸猿声啼不住，\n轻舟已过万重山。",
        )
        poem_content = {
            "prompt": "两岸猿声啼不住，\n___。",
            "answers": ["轻舟已过万重山"],
            "explanation": "诗句节选。",
        }
        Card.objects.create(target=ensure_default_target(poem), content=poem_content)
        pk_poem = post(
            self.ca,
            "arena/enter",
            {"collections": [poem_col.pk], "mode": "invite", "player": self.b.pk, "size": 1},
        ).json()["room"]
        post(self.cb, f"arena/{pk_poem}/act", {"action": "accept"})
        self.assertEqual(Duel.objects.get(pk=pk_poem).state, "ready")
        for c in (self.ca, self.cb):
            post(c, f"arena/{pk_poem}/act", {"action": "ready"})
        Duel.objects.filter(pk=pk_poem).update(clock=timezone.now() - timedelta(seconds=10))
        stop_poem = post(
            self.ca,
            f"arena/{pk_poem}/act",
            {"number": 1, "action": "stop", "digest": hashlib.sha256(wav_file().read()).hexdigest()},
        ).json()["submission"]
        with patch(
            "arena.ai.judge_audio",
            return_value=judge_ok(["partial"], kind="passage", mode="passage_recitation"),
        ):
            res_poem = self.ca.post(
                f"/api/arena/{pk_poem}/audio", {"submission": stop_poem, "audio": wav_file()}
            ).json()
        self.assertEqual(Submission.objects.get(pk=stop_poem).status, "incorrect")
        self.assertEqual(res_poem["state"], "playing")
        Duel.objects.filter(pk=pk_poem).update(clock=timezone.now() - timedelta(seconds=31))
        self.assertEqual(self.ca.get(f"/api/arena/{pk_poem}").json()["outcome"], "no_point")
        self.settle(pk_poem)

        digest = hashlib.sha256(wav_file().read()).hexdigest()
        now_ref = [timezone.now().replace(microsecond=0)]

        with patch("django.utils.timezone.now", side_effect=lambda: now_ref[0]):

            def open_round():
                now_ref[0] += timedelta(seconds=10)
                pk_r = self.round()
                Duel.objects.filter(pk=pk_r).update(clock=now_ref[0])
                return pk_r, now_ref[0]

            def stop_at(client, pk_r, offset_s):
                base_clock = Duel.objects.get(pk=pk_r).clock
                now_ref[0] = base_clock + timedelta(seconds=offset_s)
                return post(
                    client,
                    f"arena/{pk_r}/act",
                    {"number": 1, "action": "stop", "digest": digest},
                ).json()["submission"]

            # 1) Single partial holds before exact 3s boundary, then settles via maintain_rooms()
            # (verified in DB before GET) and preserves status fields on reveal and finished.
            pk, base = open_round()
            sub_a = stop_at(self.ca, pk, 5)
            now_ref[0] = base + timedelta(seconds=6)
            with patch("arena.ai.judge_audio", return_value=judge_ok(["complete", "partial"])):
                graded = self.ca.post(
                    f"/api/arena/{pk}/audio", {"submission": sub_a, "audio": wav_file()}
                ).json()
            self.assertEqual(Submission.objects.get(pk=sub_a).status, "partial")
            self.assertEqual(graded["state"], "playing")
            self.assertEqual(graded["submission"], "partial")
            self.assertNotIn("status", graded)
            self.assertNotIn("opponent_status", graded)
            self.assertNotIn("winner_status", graded)

            now_ref[0] = base + timedelta(seconds=7.9)
            maintain_rooms()
            self.assertEqual(Duel.objects.get(pk=pk).state, "playing")
            self.assertEqual(Round.objects.get(duel_id=pk, number=1).outcome, "")

            now_ref[0] = base + timedelta(seconds=8)
            maintain_rooms()
            self.assertEqual(Duel.objects.get(pk=pk).state, "reveal")
            turn = Round.objects.get(duel_id=pk, number=1)
            self.assertEqual((turn.outcome, turn.winner_id), ("point", self.a.pk))

            room_a = self.ca.get(f"/api/arena/{pk}").json()
            room_b = self.cb.get(f"/api/arena/{pk}").json()
            self.assertEqual((room_a["state"], room_a["outcome"], room_a["point"]), ("reveal", "point", self.a.pk))
            self.assertEqual(
                (room_a["status"], room_a["opponent_status"], room_a["winner_status"]),
                ("partial", None, "partial"),
            )
            self.assertEqual(
                (room_b["status"], room_b["opponent_status"], room_b["winner_status"]),
                (None, "partial", "partial"),
            )
            now_ref[0] = Duel.objects.get(pk=pk).clock
            maintain_rooms()
            self.assertEqual(Duel.objects.get(pk=pk).state, "finished")
            fin_a = self.ca.get(f"/api/arena/{pk}").json()
            fin_b = self.cb.get(f"/api/arena/{pk}").json()
            self.assertEqual(
                (fin_a["state"], fin_a["status"], fin_a["opponent_status"], fin_a["winner_status"]),
                ("finished", "partial", None, "partial"),
            )
            self.assertEqual(
                (fin_b["state"], fin_b["status"], fin_b["opponent_status"], fin_b["winner_status"]),
                ("finished", None, "partial", "partial"),
            )

            # 2) Separate GET path settles an expired 3s window without maintain_rooms().
            pk, base = open_round()
            sub_a = stop_at(self.ca, pk, 5)
            now_ref[0] = base + timedelta(seconds=5.5)
            with patch("arena.ai.judge_audio", return_value=judge_ok(["complete", "partial"])):
                self.ca.post(f"/api/arena/{pk}/audio", {"submission": sub_a, "audio": wav_file()})
            now_ref[0] = base + timedelta(seconds=8)
            res_get = self.ca.get(f"/api/arena/{pk}").json()
            self.assertEqual((res_get["state"], res_get["point"]), ("reveal", self.a.pk))
            self.assertEqual(
                (res_get["status"], res_get["opponent_status"], res_get["winner_status"]),
                ("partial", None, "partial"),
            )
            now_ref[0] = Duel.objects.get(pk=pk).clock
            fin_get = self.cb.get(f"/api/arena/{pk}").json()
            self.assertEqual(
                (fin_get["state"], fin_get["status"], fin_get["opponent_status"], fin_get["winner_status"]),
                ("finished", None, "partial", "partial"),
            )

            # 3) Reverse grading order: 6.5s complete grades BEFORE 5s partial; still stays open
            # until the earlier stop grades, then B wins cleanly and both players see statuses.
            pk, base = open_round()
            sub_a = stop_at(self.ca, pk, 5)
            sub_b = stop_at(self.cb, pk, 6.5)
            now_ref[0] = base + timedelta(seconds=7)
            with patch("arena.ai.judge_audio", return_value=judge_ok(["complete", "complete"])):
                res_b = self.cb.post(
                    f"/api/arena/{pk}/audio", {"submission": sub_b, "audio": wav_file()}
                ).json()
            self.assertEqual(res_b["state"], "playing")
            self.assertNotIn("opponent_status", res_b)
            with patch("arena.ai.judge_audio", return_value=judge_ok(["partial", "partial"])):
                res_a = self.ca.post(
                    f"/api/arena/{pk}/audio", {"submission": sub_a, "audio": wav_file()}
                ).json()
            self.assertEqual((res_a["state"], res_a["point"]), ("reveal", self.b.pk))
            self.assertEqual(
                (res_a["status"], res_a["opponent_status"], res_a["winner_status"]),
                ("partial", "correct", "correct"),
            )
            rev_b = self.cb.get(f"/api/arena/{pk}").json()
            self.assertEqual(
                (rev_b["status"], rev_b["opponent_status"], rev_b["winner_status"]),
                ("correct", "partial", "correct"),
            )
            now_ref[0] = Duel.objects.get(pk=pk).clock
            fin_a = self.ca.get(f"/api/arena/{pk}").json()
            fin_b = self.cb.get(f"/api/arena/{pk}").json()
            self.assertEqual(
                (fin_a["state"], fin_a["status"], fin_a["opponent_status"], fin_a["winner_status"]),
                ("finished", "partial", "correct", "correct"),
            )
            self.assertEqual(
                (fin_b["state"], fin_b["status"], fin_b["opponent_status"], fin_b["winner_status"]),
                ("finished", "correct", "partial", "correct"),
            )

            # 4) Reverse grading order where 5s partial beats slower 9s complete (9s grades first).
            pk, base = open_round()
            sub_a = stop_at(self.ca, pk, 5)
            sub_b = stop_at(self.cb, pk, 9)
            now_ref[0] = base + timedelta(seconds=9.5)
            with patch("arena.ai.judge_audio", return_value=judge_ok(["complete", "complete"])):
                first_res = self.cb.post(
                    f"/api/arena/{pk}/audio", {"submission": sub_b, "audio": wav_file()}
                ).json()
            self.assertEqual(first_res["state"], "playing")
            with patch("arena.ai.judge_audio", return_value=judge_ok(["partial", "complete"])):
                second_res = self.ca.post(
                    f"/api/arena/{pk}/audio", {"submission": sub_a, "audio": wav_file()}
                ).json()
            self.assertEqual(
                (second_res["state"], second_res["point"], second_res["status"], second_res["opponent_status"], second_res["winner_status"]),
                ("reveal", self.a.pk, "partial", "correct", "partial"),
            )
            self.settle(pk)

            # 5) Partial settles immediately when opponent finishes incorrect inside 3s window.
            pk, base = open_round()
            sub_a = stop_at(self.ca, pk, 5)
            sub_b = stop_at(self.cb, pk, 6.5)
            now_ref[0] = base + timedelta(seconds=7)
            with patch("arena.ai.judge_audio", return_value=judge_ok(["complete", "partial"])):
                self.ca.post(f"/api/arena/{pk}/audio", {"submission": sub_a, "audio": wav_file()})
            with patch("arena.ai.judge_audio", return_value=judge_ok(["complete", "incorrect"])):
                res = self.cb.post(f"/api/arena/{pk}/audio", {"submission": sub_b, "audio": wav_file()}).json()
            self.assertEqual(
                (res["state"], res["point"], res["status"], res["opponent_status"], res["winner_status"]),
                ("reveal", self.a.pk, "incorrect", "partial", "partial"),
            )
            self.settle(pk)

            # 6) Two partial submissions: earlier stopped wins (eff 8s < 9s).
            pk, base = open_round()
            sub_a = stop_at(self.ca, pk, 5)
            sub_b = stop_at(self.cb, pk, 6)
            now_ref[0] = base + timedelta(seconds=6.5)
            with patch("arena.ai.judge_audio", return_value=judge_ok(["partial", "partial"])):
                self.ca.post(f"/api/arena/{pk}/audio", {"submission": sub_a, "audio": wav_file()})
                res = self.cb.post(f"/api/arena/{pk}/audio", {"submission": sub_b, "audio": wav_file()}).json()
            self.assertEqual(
                (res["state"], res["point"], res["status"], res["opponent_status"], res["winner_status"]),
                ("reveal", self.a.pk, "partial", "partial", "partial"),
            )
            self.settle(pk)

            # 7) Exact effective-time tie (partial at 5s -> 8s vs correct at 8s) awards point to correct.
            pk, base = open_round()
            sub_a = stop_at(self.ca, pk, 5)
            sub_b = stop_at(self.cb, pk, 8)
            now_ref[0] = base + timedelta(seconds=8.5)
            with patch("arena.ai.judge_audio", return_value=judge_ok(["partial", "complete"])):
                self.ca.post(f"/api/arena/{pk}/audio", {"submission": sub_a, "audio": wav_file()})
            with patch("arena.ai.judge_audio", return_value=judge_ok(["complete", "complete"])):
                res = self.cb.post(f"/api/arena/{pk}/audio", {"submission": sub_b, "audio": wav_file()}).json()
            self.assertEqual(
                (res["state"], res["point"], res["status"], res["opponent_status"], res["winner_status"]),
                ("reveal", self.b.pk, "correct", "partial", "correct"),
            )
            self.settle(pk)

            # 8) Near round deadline: unopposed 28.5s partial settles at exact 30s deadline via worker.
            pk, base = open_round()
            sub_a = stop_at(self.ca, pk, 28.5)
            now_ref[0] = base + timedelta(seconds=29)
            with patch("arena.ai.judge_audio", return_value=judge_ok(["partial", "complete"])):
                self.ca.post(f"/api/arena/{pk}/audio", {"submission": sub_a, "audio": wav_file()})
            now_ref[0] = base + timedelta(seconds=29.9)
            maintain_rooms()
            self.assertEqual(Duel.objects.get(pk=pk).state, "playing")
            now_ref[0] = base + timedelta(seconds=30)
            maintain_rooms()
            self.assertEqual(Duel.objects.get(pk=pk).state, "reveal")
            self.assertEqual(Round.objects.get(duel_id=pk, number=1).winner_id, self.a.pk)
            self.settle(pk)

            # 9) Near round deadline overtake: 28.5s partial overtaken by 29.5s complete even when
            # B's grading finishes after the 30s round deadline (at t=31s).
            pk, base = open_round()
            sub_a = stop_at(self.ca, pk, 28.5)
            now_ref[0] = base + timedelta(seconds=29)
            with patch("arena.ai.judge_audio", return_value=judge_ok(["partial", "complete"])):
                res_a = self.ca.post(f"/api/arena/{pk}/audio", {"submission": sub_a, "audio": wav_file()}).json()
            self.assertEqual(res_a["state"], "playing")
            sub_b = stop_at(self.cb, pk, 29.5)
            now_ref[0] = base + timedelta(seconds=30.5)
            maintain_rooms()
            self.assertEqual(Duel.objects.get(pk=pk).state, "playing")
            self.assertEqual(Round.objects.get(duel_id=pk, number=1).outcome, "")
            now_ref[0] = base + timedelta(seconds=31)
            with patch("arena.ai.judge_audio", return_value=judge_ok(["complete", "complete"])):
                res_b = self.cb.post(f"/api/arena/{pk}/audio", {"submission": sub_b, "audio": wav_file()}).json()
            self.assertEqual((res_b["state"], res_b["point"]), ("reveal", self.b.pk))
            self.assertEqual(
                (res_b["status"], res_b["opponent_status"], res_b["winner_status"]),
                ("correct", "partial", "correct"),
            )
            self.settle(pk)

            # 10) Error before partial effective time voids round; error after partial effective time does not.
            for err_offset, expected_outcome, expected_point, expected_final in [
                (6, "void", None, "cancelled"),
                (9, "point", self.a.pk, "finished"),
            ]:
                pk, base = open_round()
                sub_a = stop_at(self.ca, pk, 5)
                sub_b = stop_at(self.cb, pk, err_offset)
                Submission.objects.filter(pk=sub_a).update(status="partial")
                Submission.objects.filter(pk=sub_b).update(status="error")
                res = self.ca.get(f"/api/arena/{pk}").json()
                self.assertEqual((res["outcome"], res["point"]), (expected_outcome, expected_point))
                self.assertEqual(
                    (res["status"], res["opponent_status"], res["winner_status"]),
                    ("partial", "error", None if expected_point is None else "partial"),
                )
                self.assertEqual(self.settle(pk)["state"], expected_final)

    def test_matchmaking_intersection_and_no_duplicate_items(self):
        other = Collection.objects.create(name="History")
        request = {**self.scope, "mode": "match", "minimum": 1, "maximum": 2}
        self.assertTrue(
            post(
                self.ca,
                "arena/enter",
                {**request, "collections": [other.id, self.collection.id]},
            ).json()["queued"]
        )
        pk = post(self.cb, "arena/enter", request).json()["room"]
        duel = Duel.objects.get(pk=pk)
        self.assertEqual(duel.scope, [self.collection.id])
        self.assertEqual(duel.size, 1)
        self.assertFalse(Ticket.objects.exists())
        self.assertEqual(duel.rounds.count(), 1)

    def extra_items(self, count):
        for n in range(count):
            item = Item.objects.create(
                collection=self.collection, kind="knowledge", text=f"Extra item {n}"
            )
            Card.objects.create(target=ensure_default_target(item), content=CONTENT)

    def invite_duel(self, size):
        pk = post(
            self.ca,
            "arena/enter",
            {**self.scope, "mode": "invite", "player": self.b.pk, "size": size},
        ).json()["room"]
        post(self.cb, f"arena/{pk}/act", {"action": "accept"})
        return pk

    def parse_dt(self, value):
        return timezone.datetime.fromisoformat(value.replace("Z", "+00:00"))

    def ms(self, value):
        return value.replace(microsecond=(value.microsecond // 1000) * 1000)

    def test_instant_ready_and_zero_jobs_for_one_two_and_five_question_matches(self):
        pk = self.invite_duel(1)
        data = self.ca.get(f"/api/arena/{pk}").json()
        self.assertEqual((data["state"], data["generated"], data["pending"]), ("ready", 1, 0))
        self.assertFalse(Job.objects.exists())

        self.extra_items(4)
        users = [User.objects.create_user(n, first_name=n) for n in ("U1", "U2")]
        c1, c2 = Client(), Client()
        for c, u in zip((c1, c2), users):
            c.force_login(u)
        pk2 = post(
            c1,
            "arena/enter",
            {**self.scope, "mode": "invite", "player": users[1].pk, "size": 2},
        ).json()["room"]
        post(c2, f"arena/{pk2}/act", {"action": "accept"})
        data2 = c1.get(f"/api/arena/{pk2}").json()
        self.assertEqual((data2["state"], data2["generated"], data2["pending"]), ("ready", 2, 0))
        self.assertNotIn("prompt", data2)
        self.assertNotIn("rounds", data2)

        users = [User.objects.create_user(n, first_name=n) for n in ("U3", "U4")]
        c3, c4 = Client(), Client()
        for c, u in zip((c3, c4), users):
            c.force_login(u)
        body = {**self.scope, "mode": "match", "minimum": 5, "maximum": 5}
        self.assertTrue(post(c3, "arena/enter", body).json()["queued"])
        pk3 = post(c4, "arena/enter", body).json()["room"]
        duel3 = Duel.objects.get(pk=pk3)
        self.assertEqual((duel3.size, duel3.state, duel3.item_scope), (5, "ready", []))
        self.assertEqual(duel3.rounds.filter(content__isnull=False).count(), 5)
        self.assertFalse(Job.objects.exists())
        data3 = c3.get(f"/api/arena/{pk3}").json()
        self.assertEqual((data3["state"], data3["generated"], data3["pending"]), ("ready", 5, 0))
        for c in (c3, c4):
            post(c, f"arena/{pk3}/act", {"action": "ready"})
        playing = c3.get(f"/api/arena/{pk3}").json()
        self.assertEqual((playing["state"], playing["number"]), ("playing", 1))
        self.assertNotIn("prompt", playing)
        self.assertNotIn("rounds", playing)

    def test_seven_second_reveal_boundary_and_ready_next_round(self):
        self.extra_items(1)
        pk = self.invite_duel(2)
        for c in (self.ca, self.cb):
            post(c, f"arena/{pk}/act", {"action": "ready"})
        base = Duel.objects.get(pk=pk).clock
        now_ref = [base]
        with patch("django.utils.timezone.now", side_effect=lambda: now_ref[0]):
            data = self.ca.get(f"/api/arena/{pk}").json()
            self.assertEqual(data["state"], "playing")
            self.assertIn("prompt", data)
            self.assertNotIn("back", data)
            self.assertNotIn("rounds", data)
            self.assertEqual(self.parse_dt(data["deadline"]), self.ms(base + timedelta(seconds=30)))
            round_ids = []
            now_ref[0] = base + timedelta(seconds=29, milliseconds=900)
            maintain_rooms()
            self.assertEqual(Duel.objects.get(pk=pk).state, "playing")
            now_ref[0] = base + timedelta(seconds=30)
            data = self.ca.get(f"/api/arena/{pk}").json()
            self.assertEqual((data["state"], data["number"]), ("reveal", 1))
            self.assertEqual(self.parse_dt(data["clock"]), self.ms(base + timedelta(seconds=37)))
            self.assertFalse(data["last_round"])
            round_ids.append(data["round_id"])
            now_ref[0] = base + timedelta(seconds=36, milliseconds=900)
            maintain_rooms()
            duel = Duel.objects.get(pk=pk)
            self.assertEqual((duel.state, duel.number), ("reveal", 1))
            now_ref[0] = base + timedelta(seconds=37)
            data = self.cb.get(f"/api/arena/{pk}").json()
            self.assertEqual((data["state"], data["number"]), ("playing", 2))
            self.assertEqual(self.parse_dt(data["deadline"]), self.ms(base + timedelta(seconds=67)))
            self.assertIn("prompt", data)
            self.assertNotIn("back", data)
            now_ref[0] = base + timedelta(seconds=67)
            data = self.ca.get(f"/api/arena/{pk}").json()
            self.assertEqual((data["state"], data["last_round"]), ("reveal", True))
            self.assertEqual(self.parse_dt(data["clock"]), self.ms(base + timedelta(seconds=74)))
            round_ids.append(data["round_id"])
            self.assertEqual(len(set(round_ids)), 2)
            now_ref[0] = base + timedelta(seconds=74)
            data = self.ca.get(f"/api/arena/{pk}").json()
            self.assertEqual(data["state"], "finished")
            self.assertEqual((data["requested"], data["played"], data["failed"]), (2, 2, 0))
            self.assertEqual([r["number"] for r in data["rounds"]], [1, 2])

    def test_all_void_cancels_and_legacy_generating_room_settles_safely(self):
        pk = self.invite_duel(1)
        for c in (self.ca, self.cb):
            post(c, f"arena/{pk}/act", {"action": "ready"})
        base = Duel.objects.get(pk=pk).clock
        turn = Round.objects.get(duel_id=pk, number=1)
        Submission.objects.create(
            round=turn,
            user=self.a,
            stopped=base + timedelta(seconds=5),
            expires=base + timedelta(seconds=25),
            status="error",
        )
        now_ref = [base + timedelta(seconds=30)]
        with patch("django.utils.timezone.now", side_effect=lambda: now_ref[0]):
            data = self.ca.get(f"/api/arena/{pk}").json()
            self.assertEqual((data["state"], data["outcome"]), ("reveal", "void"))
            now_ref[0] = base + timedelta(seconds=37)
            data = self.ca.get(f"/api/arena/{pk}").json()
        self.assertEqual(data["state"], "cancelled")
        self.assertEqual(data["message"], "All rounds were void. No medal was awarded.")
        self.assertIsNone(data["winner"])
        self.assertEqual((data["requested"], data["played"], data["failed"]), (1, 1, 0))

        # Legacy generating duel with 0 ready rounds cancels safely.
        legacy = Duel.objects.create(
            a=self.a, b=self.b, scope=[self.collection.pk], size=1, mode="invite", state="generating"
        )
        Round.objects.create(duel=legacy, number=1, target=ensure_default_target(self.item))
        legacy_data = self.ca.get(f"/api/arena/{legacy.pk}").json()
        self.assertEqual(legacy_data["state"], "cancelled")
        self.assertEqual(
            legacy_data["message"], "Question generation failed. Start a new match to try again."
        )

    def test_ready_expiry_and_unattended_worker_advancement(self):
        self.extra_items(4)
        now_ref = [timezone.now()]
        with patch("django.utils.timezone.now", side_effect=lambda: now_ref[0]):
            pk = self.invite_duel(5)
            duel = Duel.objects.get(pk=pk)
            self.assertEqual(duel.state, "ready")
            ready_clock = duel.clock
            post(self.ca, f"arena/{pk}/act", {"action": "ready"})
            duel.refresh_from_db()
            self.assertEqual(
                (duel.state, duel.ready_a, duel.ready_b, duel.clock),
                ("ready", True, False, ready_clock),
            )
            now_ref[0] = ready_clock
            maintain_rooms()
            duel.refresh_from_db()
            self.assertEqual(
                (duel.state, duel.message), ("cancelled", "The ready check expired.")
            )

            pk2 = self.invite_duel(5)
            for c in (self.ca, self.cb):
                post(c, f"arena/{pk2}/act", {"action": "ready"})
            base = Duel.objects.get(pk=pk2).clock
            for offset in (30, 37, 67, 74, 104, 111, 141, 148, 178, 185):
                now_ref[0] = base + timedelta(seconds=offset)
                maintain_rooms()
            self.assertEqual(Duel.objects.get(pk=pk2).state, "finished")

    def test_feedback_pause_and_resume_buffer_across_rounds(self):
        self.extra_items(2)
        pk = self.invite_duel(3)
        now_ref = [timezone.now()]
        with patch("django.utils.timezone.now", side_effect=lambda: now_ref[0]):
            for c in (self.ca, self.cb):
                post(c, f"arena/{pk}/act", {"action": "ready"})
            base = Duel.objects.get(pk=pk).clock

            def at(seconds):
                now_ref[0] = base + timedelta(seconds=seconds)

            at(30)
            data = self.ca.get(f"/api/arena/{pk}").json()
            self.assertEqual(data["state"], "reveal")
            reveal_clock = self.parse_dt(data["clock"])
            at(31)
            post(self.ca, f"arena/{pk}/act", {"action": "feedback_pause", "number": 1})
            paused = Duel.objects.get(pk=pk)
            self.assertIsNotNone(paused.pause_a_since)
            self.assertEqual(self.ms(paused.clock), reveal_clock)
            at(41)
            post(self.ca, f"arena/{pk}/act", {"action": "feedback_resume", "number": 1})
            buffered = Duel.objects.get(pk=pk)
            self.assertTrue(buffered.reveal_resuming)
            self.assertEqual(buffered.clock, base + timedelta(seconds=44))
            at(44)
            maintain_rooms()
            duel = Duel.objects.get(pk=pk)
            self.assertEqual(
                (duel.state, duel.number, duel.clock, duel.reveal_resuming),
                ("playing", 2, base + timedelta(seconds=44), False),
            )
            at(74)
            self.assertEqual(self.ca.get(f"/api/arena/{pk}").json()["state"], "reveal")
            at(81)
            self.assertEqual(self.ca.get(f"/api/arena/{pk}").json()["number"], 3)
            at(111)
            data = self.ca.get(f"/api/arena/{pk}").json()
            self.assertEqual((data["state"], data["last_round"]), ("reveal", True))
            at(118)
            data = self.ca.get(f"/api/arena/{pk}").json()
            self.assertEqual((data["state"], data["requested"], data["played"], data["failed"]), ("finished", 3, 3, 0))

    def test_concurrent_polls_and_maintenance_cannot_corrupt_room(self):
        self.extra_items(2)
        pk = self.invite_duel(3)
        now_ref = [timezone.now()]
        with patch("django.utils.timezone.now", side_effect=lambda: now_ref[0]):
            for c in (self.ca, self.cb):
                post(c, f"arena/{pk}/act", {"action": "ready"})
            base = Duel.objects.get(pk=pk).clock

            def at(seconds):
                now_ref[0] = base + timedelta(seconds=seconds)

            at(5)
            turn = Round.objects.get(duel_id=pk, number=1)
            Submission.objects.create(
                round=turn,
                user=self.a,
                stopped=base + timedelta(seconds=5),
                expires=base + timedelta(seconds=25),
                status="correct",
            )
            at(30)
            data_a = self.ca.get(f"/api/arena/{pk}").json()
            self.assertEqual((data_a["state"], data_a["point"]), ("reveal", self.a.pk))
            stale_reveal = Duel.objects.get(pk=pk)
            at(37)
            data_a = self.ca.get(f"/api/arena/{pk}").json()
            data_b = self.cb.get(f"/api/arena/{pk}").json()
            self.assertEqual((data_a["state"], data_a["number"]), ("playing", 2))
            self.assertEqual((data_b["state"], data_b["number"]), ("playing", 2))
            self.assertEqual(data_a["deadline"], data_b["deadline"])
            advance(stale_reveal, base + timedelta(seconds=40))
            duel = Duel.objects.get(pk=pk)
            self.assertEqual((duel.state, duel.number, duel.clock), ("playing", 2, base + timedelta(seconds=37)))
            for offset in (67, 74, 104, 111):
                at(offset)
                maintain_rooms()
            final = self.ca.get(f"/api/arena/{pk}").json()
            self.assertEqual((final["state"], final["winner"], len(final["rounds"])), ("finished", self.a.pk, 3))
            advance(stale_reveal, base + timedelta(seconds=400))
            self.assertEqual(self.ca.get("/api/leaderboard").json()["players"][0]["medals"], 1)

    def test_reconnect_after_deadline_and_expired_upload(self):
        pk = self.round()
        receipt = post(
            self.ca,
            f"arena/{pk}/act",
            {
                "number": 1,
                "action": "stop",
                "digest": hashlib.sha256(wav_file().read()).hexdigest(),
            },
        ).json()
        Submission.objects.filter(pk=receipt["submission"]).update(
            expires=timezone.now() - timedelta(seconds=1)
        )
        duel = Duel.objects.get(pk=pk)
        duel.clock = timezone.now() - timedelta(seconds=35)
        duel.save()
        advance(duel, timezone.now())
        self.assertEqual(duel.state, "reveal")
        self.assertEqual(Round.objects.get(duel=duel).outcome, "no_point")

    def test_duel_returns_round_collection_without_item_title(self):
        self.item.title = "Water formula"
        self.item.save(update_fields=["title"])
        poetry = Collection.objects.create(name="Poetry")
        poem = Item.objects.create(
            collection=poetry,
            kind="passage",
            title="早发白帝城",
            text="两岸猿声啼不住，\n轻舟已过万重山。",
        )
        Card.objects.create(target=ensure_default_target(poem), content=CONTENT)
        pk = post(
            self.ca,
            "arena/enter",
            {
                "collections": [self.collection.pk, poetry.pk],
                "mode": "invite",
                "player": self.b.pk,
                "size": 2,
            },
        ).json()["room"]
        post(self.cb, f"arena/{pk}/act", {"action": "accept"})
        self.assertEqual(Duel.objects.get(pk=pk).state, "ready")
        self.assertFalse(Job.objects.exists())
        for client in (self.ca, self.cb):
            post(client, f"arena/{pk}/act", {"action": "ready"})
        countdown = self.ca.get(f"/api/arena/{pk}").json()
        self.assertEqual(countdown["state"], "playing")
        self.assertNotIn("prompt", countdown)
        self.assertNotIn("collection", countdown)
        self.assertNotIn("title", countdown)
        seen = set()
        for number in (1, 2):
            Duel.objects.filter(pk=pk).update(clock=timezone.now() - timedelta(seconds=1))
            turn = Round.objects.select_related("target__item__collection").get(
                duel_id=pk, number=number
            )
            playing = self.ca.get(f"/api/arena/{pk}").json()
            self.assertEqual(playing["state"], "playing")
            self.assertEqual(playing["collection"], turn.target.item.collection.name)
            self.assertNotIn("title", playing)
            seen.add((turn.target.item.kind, playing["collection"]))
            Duel.objects.filter(pk=pk).update(clock=timezone.now() - timedelta(seconds=31))
            reveal = self.ca.get(f"/api/arena/{pk}").json()
            self.assertEqual(reveal["state"], "reveal")
            self.assertEqual(reveal["collection"], turn.target.item.collection.name)
            self.assertNotIn("title", reveal)
            final = self.settle(pk)
        self.assertEqual(final["state"], "finished")
        self.assertEqual(final["collection"], turn.target.item.collection.name)
        self.assertNotIn("title", final)
        self.assertEqual(seen, {("knowledge", "Science"), ("passage", "Poetry")})


class BenchmarkEvaluatorTests(SimpleTestCase):
    def test_curated_benchmark_schema_and_baseline_classifications(self):
        from scripts import eval_card_prompts

        payload = eval_card_prompts.load_benchmark()
        cases = payload["cases"]
        self.assertEqual(len(cases), 19)
        expected_ids = {
            1, 2, 3, 8, 10, 11, 15, 30, 33, 34, 41, 42, 43, 44, 52, 53, 55, 65, 67
        }
        self.assertEqual({c["id"] for c in cases}, expected_ids)

        passed_ids, failed_ids = set(), set()
        results_by_id = {}
        for case in cases:
            for key in (
                "id",
                "collection",
                "title",
                "text",
                "baseline_card",
                "concept_mode",
                "scenarios",
                "expected_focus",
                "forbidden_substrings",
            ):
                self.assertIn(key, case)
            self.assertIsInstance(case["text"], str)
            self.assertTrue(case["text"].strip())
            self.assertIn(case["concept_mode"], ("single", "group"))

            card = case["baseline_card"]
            self.assertIsInstance(card, dict)
            self.assertIsInstance(card.get("prompt"), str)
            self.assertTrue(card["prompt"].strip())
            self.assertIsInstance(card.get("answers"), list)
            self.assertTrue(card["answers"])
            self.assertTrue(
                all(isinstance(a, str) and a.strip() for a in card["answers"])
            )
            norm_prompt = re.sub(r"_{3,}", "___", card["prompt"])
            self.assertEqual(norm_prompt.count("___"), len(card["answers"]))
            self.assertIsInstance(card.get("explanation"), str)
            self.assertTrue(card["explanation"].strip())

            res = eval_card_prompts.check_card(case, card)
            results_by_id[case["id"]] = res
            if res["passed"]:
                passed_ids.add(case["id"])
            else:
                failed_ids.add(case["id"])

        self.assertEqual(passed_ids, {1, 2, 3, 10, 30, 44, 53, 55, 67})
        self.assertEqual(failed_ids, {8, 11, 15, 33, 34, 41, 42, 43, 52, 65})
        self.assertTrue(
            any("forbidden_prompt_leak" in i for i in results_by_id[8]["issues"])
        )
        self.assertTrue(
            any("multi_item_blank" in i for i in results_by_id[15]["issues"])
        )
        self.assertTrue(
            any("multi_item_blank" in i for i in results_by_id[34]["issues"])
        )
        self.assertTrue(
            any("forbidden_prompt_leak" in i for i in results_by_id[41]["issues"])
        )
        self.assertTrue(
            any("forbidden_answer(第八)" in i for i in results_by_id[42]["issues"])
        )
        self.assertTrue(
            any("forbidden_answer(灌溉)" in i for i in results_by_id[43]["issues"])
        )
        self.assertTrue(
            any("answer_too_long" in i for i in results_by_id[65]["issues"])
        )

    def test_check_card_catches_structural_and_example_violations(self):
        from scripts import eval_card_prompts

        single_case = {
            "id": 999,
            "text": "测试材料。",
            "concept_mode": "single",
            "forbidden_substrings": ["边缘"],
            "forbidden_prompt_substrings": [],
        }
        self.assertFalse(
            eval_card_prompts.check_card(
                single_case,
                {
                    "prompt": "例如，___和___是测试。",
                    "answers": ["甲", "乙"],
                    "explanation": "解析",
                },
            )["passed"]
        )
        issues = eval_card_prompts.check_card(
            single_case,
            {
                "prompt": "例如，这里有___、___、___和___。",
                "answers": ["甲", "乙", "丙", "丁"],
                "explanation": "解析",
            },
        )["issues"]
        self.assertIn("example_marker_in_prompt", issues)
        self.assertTrue(any("exceeds_hard_max_blanks" in i for i in issues))

        group_case = {
            "id": 998,
            "text": "English test.",
            "concept_mode": "group",
            "forbidden_substrings": [],
            "forbidden_prompt_substrings": [],
        }
        self.assertTrue(
            any(
                "multi_item_blank(and)" in i
                for i in eval_card_prompts.check_card(
                    group_case,
                    {
                        "prompt": "Water forms from ___.",
                        "answers": ["hydrogen and oxygen"],
                        "explanation": "Water",
                    },
                )["issues"]
            )
        )
        self.assertTrue(
            any(
                "multi_item_blank(titles)" in i
                for i in eval_card_prompts.check_card(
                    {**group_case, "text": "中文作品"},
                    {
                        "prompt": "代表作是___。",
                        "answers": ["《雪国》《古都》"],
                        "explanation": "解析",
                    },
                )["issues"]
            )
        )

    def test_check_card_core_drift_comma_lists_and_group_reveals(self):
        from scripts import eval_card_prompts

        by_id = {c["id"]: c for c in eval_card_prompts.load_benchmark()["cases"]}

        # Core drift counterexamples vs. valid targets for IDs 42 and 43.
        drift_43 = eval_card_prompts.check_card(
            by_id[43],
            {
                "prompt": "成都平原土地肥沃，___优越。",
                "answers": ["农业条件"],
                "explanation": "成都平原农业条件优越。",
            },
        )
        self.assertFalse(drift_43["passed"])
        self.assertTrue(
            any("answer_not_in_acceptable_targets" in i for i in drift_43["issues"])
        )
        self.assertTrue(
            eval_card_prompts.check_card(
                by_id[43],
                {
                    "prompt": "___工程保障了成都平原的灌溉与农业生产。",
                    "answers": ["都江堰"],
                    "explanation": "都江堰保障了成都平原农业。",
                },
            )["passed"]
        )
        drift_42 = eval_card_prompts.check_card(
            by_id[42],
            {
                "prompt": "堪培拉是澳大利亚___的内陆城市。",
                "answers": ["最大"],
                "explanation": "堪培拉是澳大利亚最大的内陆城市。",
            },
        )
        self.assertFalse(drift_42["passed"])
        self.assertTrue(
            eval_card_prompts.check_card(
                by_id[42],
                {
                    "prompt": "澳大利亚的首都是___。",
                    "answers": ["堪培拉"],
                    "explanation": "澳大利亚的首都是堪培拉。",
                },
            )["passed"]
        )

        # Comma-packed lists fail while valid numeric commas and idioms pass.
        self.assertTrue(
            any(
                "multi_item_blank(,)" in i
                for i in eval_card_prompts.check_card(
                    by_id[3],
                    {
                        "prompt": "Water forms from ___.",
                        "answers": ["hydrogen, oxygen"],
                        "explanation": "Water",
                    },
                )["issues"]
            )
        )
        self.assertTrue(
            eval_card_prompts.check_card(
                {"id": 997, "text": "约 1,000 米。", "concept_mode": "single"},
                {"prompt": "约___米。", "answers": ["1,000"], "explanation": "数值"},
            )["passed"]
        )
        self.assertFalse(
            eval_card_prompts.check_card(
                by_id[1],
                {
                    "prompt": "法家代表人物有___。",
                    "answers": ["商鞅，韩非子"],
                    "explanation": "法家代表",
                },
            )["passed"]
        )
        self.assertFalse(
            eval_card_prompts.check_card(
                by_id[30],
                {
                    "prompt": "拉丁美洲文学的三种源流是___和___。",
                    "answers": ["欧洲文学，非洲文化", "本土原住民文学"],
                    "explanation": "拉美文学源流",
                },
            )["passed"]
        )
        self.assertTrue(
            eval_card_prompts.check_card(
                by_id[11],
                {
                    "prompt": "欧·亨利式结尾的特点是“___”。",
                    "answers": ["意料之外，情理之中"],
                    "explanation": "欧·亨利式结尾",
                },
            )["passed"]
        )

        # 4+ item group reveal requirements (ID 10 min 1; ID 34 min 3), bare book titles,
        # overlap checks, and standalone valid fallbacks.
        bad_id34 = eval_card_prompts.check_card(
            by_id[34],
            {
                "prompt": "“六书”中的两种构字法是___和___。",
                "answers": ["象形", "指事"],
                "explanation": "六书包含象形与指事。",
            },
        )
        self.assertFalse(bad_id34["passed"])
        self.assertTrue(
            any("insufficient_group_reveal(shown=0<3)" in i for i in bad_id34["issues"])
        )
        leaked_id34 = eval_card_prompts.check_card(
            by_id[34],
            {
                "prompt": "“六书”包括象形、指事、会意、___、___和___。",
                "answers": ["象形", "指事", "会意"],
                "explanation": "六书之三",
            },
        )
        self.assertFalse(leaked_id34["passed"])
        self.assertTrue(
            any("group_answer_leaked_in_prompt" in i for i in leaked_id34["issues"])
        )
        self.assertTrue(
            eval_card_prompts.check_card(
                by_id[34],
                {
                    "prompt": "东汉许慎在《___》中系统阐释了六书。",
                    "answers": ["说文解字"],
                    "explanation": "许慎著《说文解字》。",
                },
            )["passed"]
        )
        bad_id10 = eval_card_prompts.check_card(
            by_id[10],
            {
                "prompt": "欧·亨利的两部代表作是《___》和《___》。",
                "answers": ["麦琪的礼物", "二十年后"],
                "explanation": "欧·亨利作品。",
            },
        )
        self.assertFalse(bad_id10["passed"])
        self.assertTrue(
            any("insufficient_group_reveal(shown=0<1)" in i for i in bad_id10["issues"])
        )
        self.assertTrue(
            eval_card_prompts.check_card(
                by_id[10],
                {
                    "prompt": "欧·亨利的代表作有《麦琪的礼物》、《___》和《___》。",
                    "answers": ["二十年后", "警察与赞美诗"],
                    "explanation": "欧·亨利作品。",
                },
            )["passed"]
        )

    def test_analyze_variation_distinguishes_fixed_insufficient_and_varied(self):
        from scripts import eval_card_prompts

        by_id = {c["id"]: c for c in eval_card_prompts.load_benchmark()["cases"]}
        case34 = by_id[34]

        def wrap(card, case=case34):
            return {
                "card": card,
                "error": None,
                "elapsed_s": 0.1,
                "check": eval_card_prompts.check_card(case, card),
            }

        same_group = {
            "prompt": "“六书”包括象形、指事、会意、___、___和___。",
            "answers": ["形声", "转注", "假借"],
            "explanation": "六书之三",
        }
        other_group = {
            "prompt": "“六书”包括___、___、___、形声、转注和假借。",
            "answers": ["象形", "指事", "会意"],
            "explanation": "六书另三",
        }
        leaked_a = {
            "prompt": "“六书”包括象形、指事、会意、___、___和___。",
            "answers": ["象形", "指事", "会意"],
            "explanation": "重复泄露",
        }
        leaked_b = {
            "prompt": "“六书”包括___、___、___、形声、转注和假借。",
            "answers": ["形声", "转注", "假借"],
            "explanation": "重复泄露",
        }
        standalone = {
            "prompt": "东汉许慎在《___》中系统阐释了六书。",
            "answers": ["说文解字"],
            "explanation": "《说文解字》",
        }

        fixed_var = eval_card_prompts._analyze_variation(
            case34, [wrap(same_group), wrap(same_group), wrap(standalone)]
        )
        self.assertNotIn("revealed_sets", fixed_var)
        self.assertEqual(fixed_var["rotation_status"], "fixed")
        self.assertEqual(fixed_var["group_runs"], 2)
        self.assertEqual(fixed_var["unique_revealed_sets"], 1)

        leaked_var = eval_card_prompts._analyze_variation(
            case34, [wrap(leaked_a), wrap(leaked_b)]
        )
        self.assertEqual(leaked_var["rotation_status"], "insufficient_samples")
        self.assertEqual(leaked_var["group_runs"], 0)
        self.assertEqual(leaked_var["unique_revealed_sets"], 0)

        insufficient_var = eval_card_prompts._analyze_variation(
            case34, [wrap(same_group), wrap(standalone), wrap(standalone)]
        )
        self.assertEqual(insufficient_var["rotation_status"], "insufficient_samples")
        self.assertEqual(insufficient_var["group_runs"], 1)

        varied_var = eval_card_prompts._analyze_variation(
            case34, [wrap(same_group), wrap(other_group), wrap(standalone)]
        )
        self.assertEqual(varied_var["rotation_status"], "varied")
        self.assertEqual(varied_var["group_runs"], 2)
        self.assertEqual(varied_var["unique_revealed_sets"], 2)

        case10 = by_id[10]
        id10_run1 = {
            "prompt": "欧·亨利代表作有《麦琪的礼物》、《___》、《___》和《___》。",
            "answers": ["二十年后", "警察与赞美诗", "最后一片常春藤叶"],
            "explanation": "欧·亨利作品",
        }
        id10_run2 = {
            "prompt": "欧·亨利代表作有《___》、《二十年后》、《___》和《___》。",
            "answers": ["麦琪的礼物", "警察与赞美诗", "最后一片常春藤叶"],
            "explanation": "欧·亨利作品",
        }
        id10_var = eval_card_prompts._analyze_variation(
            case10, [wrap(id10_run1, case10), wrap(id10_run2, case10)]
        )
        self.assertEqual(id10_var["rotation_status"], "varied")
        self.assertEqual(id10_var["group_runs"], 2)
        self.assertEqual(id10_var["unique_revealed_sets"], 2)

    def test_evaluator_offline_report(self):
        from scripts import eval_card_prompts

        with tempfile.TemporaryDirectory() as tmp:
            out_path = Path(tmp) / "offline.md"
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = eval_card_prompts.main(
                    ["--mode", "offline", "--output", str(out_path)]
                )
            self.assertEqual(rc, 0)
            self.assertIn("Legacy=9/19 (err=0)", buf.getvalue())
            text = out_path.read_text(encoding="utf-8")
            self.assertIn("9 / 19", text)
            self.assertIn("Provider / Generation Errors | 0 | 0", text)
            self.assertIn("ID 42 [地理常识", text)

    def test_evaluator_mocked_live_report_scenarios(self):
        from scripts import eval_card_prompts

        cases = [
            c
            for c in eval_card_prompts.load_benchmark()["cases"]
            if c["id"] in (10, 34, 43, 53)
        ]
        seen_refresh_calls = []
        seen_duel_calls = []
        multi_idx = {"34": 0, "10": 0}

        def fake_request(role, messages):
            self.assertEqual(role, "card")
            user_payload = json.loads(messages[1]["content"])
            sys_prompt = messages[0]["content"]
            src_text = user_payload["source"]["text"]
            prev = user_payload.get("previous_prompt")
            if "30 seconds" in sys_prompt:
                seen_duel_calls.append((user_payload["source"]["title"], prev))
            elif prev is not None:
                seen_refresh_calls.append((user_payload["source"]["title"], prev))
            if "六书" in src_text:
                options = [
                    {
                        "prompt": "“六书”包括象形、指事、会意、___、___和___。",
                        "answers": ["形声", "转注", "假借"],
                        "explanation": "六书之三",
                    },
                    {
                        "prompt": "“六书”包括___、___、___、形声、转注和假借。",
                        "answers": ["象形", "指事", "会意"],
                        "explanation": "六书另三",
                    },
                    {
                        "prompt": "“六书”包括象形、___、会意、___、转注和___。",
                        "answers": ["指事", "形声", "假借"],
                        "explanation": "六书混选",
                    },
                ]
                i = multi_idx["34"] % len(options)
                multi_idx["34"] += 1
                return options[i]
            if "欧·亨利" in src_text:
                options = [
                    {
                        "prompt": "欧·亨利代表作有《麦琪的礼物》、___、___和___。",
                        "answers": ["《二十年后》", "《警察与赞美诗》", "《最后一片常春藤叶》"],
                        "explanation": "欧·亨利作品",
                    },
                    {
                        "prompt": "欧·亨利代表作有___、《二十年后》、___和___。",
                        "answers": ["《麦琪的礼物》", "《警察与赞美诗》", "《最后一片常春藤叶》"],
                        "explanation": "欧·亨利作品",
                    },
                ]
                i = multi_idx["10"] % len(options)
                multi_idx["10"] += 1
                return options[i]
            if "天府之国" in src_text:
                return {
                    "prompt": "成都平原得益于___工程的灌溉，被称为“天府之国”。",
                    "answers": ["都江堰"],
                    "explanation": "都江堰保障了成都平原农业。",
                }
            return {
                "prompt": "《驿站长》开启了关注底层“___”的传统。",
                "answers": ["小人物"],
                "explanation": "《驿站长》主题。",
            }

        with patch("arena.ai.request_json", side_effect=fake_request):
            evaluation = eval_card_prompts.evaluate_cases(cases, mode="live", runs=3)
            report = eval_card_prompts.render_markdown_report(evaluation, mode="live")

        by_id = {c["id"]: c for c in cases}
        self.assertEqual(
            seen_refresh_calls,
            [
                (by_id[43]["title"], by_id[43]["refresh_previous_prompt"]),
                (by_id[43]["title"], by_id[43]["refresh_previous_prompt"]),
                (by_id[53]["title"], by_id[53]["refresh_previous_prompt"]),
                (by_id[53]["title"], by_id[53]["refresh_previous_prompt"]),
            ],
        )
        self.assertEqual(
            seen_duel_calls,
            [
                (by_id[43]["title"], None),
                (by_id[43]["title"], None),
                (by_id[53]["title"], None),
                (by_id[53]["title"], None),
            ],
        )

        for row in evaluation["results"]:
            self.assertTrue(row["legacy"]["check"]["passed"])
            self.assertTrue(row["current"]["check"]["passed"])
        for extra in evaluation["extra"]:
            if extra["kind"] in ("refresh", "duel"):
                self.assertTrue(extra["legacy"]["check"]["passed"])
                self.assertTrue(extra["current"]["check"]["passed"])

        multi_items = {e["case"]["id"]: e for e in evaluation["extra"] if e["kind"] == "multi_run"}
        self.assertEqual(multi_items[34]["variation"]["rotation_status"], "varied")
        self.assertGreaterEqual(multi_items[34]["variation"]["unique_revealed_sets"], 2)
        self.assertEqual(multi_items[10]["variation"]["rotation_status"], "varied")
        self.assertIn("Scenario Checks (Refresh / Duel / Multi-Run)", report)
        self.assertIn("Rotation status:** `varied`", report)
        self.assertIn("Duel · ID 43", report)

    def test_evaluator_handles_malformed_cards_and_live_missing_key_exit_nonzero(self):
        from scripts import eval_card_prompts

        cases = [
            c
            for c in eval_card_prompts.load_benchmark()["cases"]
            if c["id"] in (1, 2)
        ]
        malformed_entry = {
            "card": {"prompt": "Missing answers ___", "explanation": 123},
            "error": None,
            "elapsed_s": 0.01,
            "check": eval_card_prompts.check_card(
                cases[0], {"prompt": "Missing answers ___", "explanation": 123}
            ),
        }
        self.assertFalse(malformed_entry["check"]["passed"])
        rendered = eval_card_prompts._fmt_card(malformed_entry)
        self.assertIn("invalid_answers", rendered)
        self.assertIn("`None`", rendered)

        with tempfile.TemporaryDirectory() as tmp:
            out_path = Path(tmp) / "live-no-key.md"
            out_buf = io.StringIO()
            err_buf = io.StringIO()
            with (
                patch.dict(
                    os.environ,
                    {"CARD_MODEL_KEY": "", "MINIMAX_API_KEY": ""},
                    clear=False,
                ),
                patch("scripts.eval_card_prompts.load_dotenv"),
                redirect_stdout(out_buf),
                redirect_stderr(err_buf),
            ):
                rc = eval_card_prompts.main(
                    ["--mode", "live", "--limit", "2", "--output", str(out_path)]
                )
            self.assertEqual(rc, 1)
            self.assertIn("err=2", out_buf.getvalue())
            self.assertIn("usable live comparison pairs", err_buf.getvalue())
            report = out_path.read_text(encoding="utf-8")
            self.assertIn("Provider / Generation Errors | 2 | 2", report)
            self.assertIn("ERROR (`The card model key is missing.`)", report)

            for empty_args in (["--ids", "99999"], ["--limit", "0"]):
                err_empty = io.StringIO()
                empty_out = Path(tmp) / "empty-live.md"
                with (
                    patch("arena.ai.request_json") as mock_req,
                    redirect_stderr(err_empty),
                ):
                    rc_empty = eval_card_prompts.main(
                        ["--mode", "live", *empty_args, "--output", str(empty_out)]
                    )
                self.assertEqual(rc_empty, 1)
                self.assertIn("no benchmark cases matched", err_empty.getvalue())
                mock_req.assert_not_called()
                self.assertFalse(empty_out.exists())

    def test_export_sqlite_handles_hash_filename_and_protects_source_file(self):
        from scripts import eval_card_prompts

        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "sample#1.sqlite3"
            conn = sqlite3.connect(db_path)
            conn.executescript(
                """
                CREATE TABLE arena_collection (id INTEGER PRIMARY KEY, name TEXT);
                CREATE TABLE arena_item (
                    id INTEGER PRIMARY KEY, collection_id INTEGER, kind TEXT,
                    title TEXT, text TEXT, archived INTEGER
                );
                CREATE TABLE arena_card (
                    id INTEGER PRIMARY KEY, item_id INTEGER, active INTEGER, content TEXT
                );
                INSERT INTO arena_collection VALUES (1, 'Geo');
                INSERT INTO arena_item VALUES (1, 1, 'knowledge', 'Capital', 'Canberra', 0);
                INSERT INTO arena_item VALUES (2, 1, 'knowledge', 'Old', 'Archived', 1);
                INSERT INTO arena_item VALUES (3, 1, 'passage', 'Poem', 'Line 1', 0);
                INSERT INTO arena_card VALUES (10, 1, 1, '{"prompt":"___","answers":["Canberra"],"explanation":"ok"}');
                """
            )
            conn.close()
            original_bytes = db_path.read_bytes()

            with patch(
                "scripts.eval_card_prompts.sqlite3.connect", wraps=sqlite3.connect
            ) as mock_connect:
                rows = eval_card_prompts.export_sqlite_items(db_path)

            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["id"], 1)
            self.assertEqual(rows[0]["baseline_card"]["answers"], ["Canberra"])
            called_uri = mock_connect.call_args[0][0]
            self.assertTrue(called_uri.startswith("file:///"))
            self.assertIn("sample%231.sqlite3?mode=ro", called_uri)
            self.assertTrue(mock_connect.call_args.kwargs.get("uri"))

            alias_path = Path(tmp) / "alias.sqlite3"
            alias_path.symlink_to(db_path)
            for same_output in (db_path, alias_path):
                err_buf = io.StringIO()
                with redirect_stderr(err_buf):
                    rc = eval_card_prompts.main(
                        [
                            "--export-sqlite",
                            str(db_path),
                            "--output",
                            str(same_output),
                        ]
                    )
                self.assertEqual(rc, 1)
                self.assertIn("Refusing to overwrite", err_buf.getvalue())
                self.assertEqual(db_path.read_bytes(), original_bytes)

            exported_json = Path(tmp) / "exported.json"
            self.assertEqual(
                eval_card_prompts.main(
                    ["--export-sqlite", str(db_path), "--output", str(exported_json)]
                ),
                0,
            )
            self.assertEqual(
                json.loads(exported_json.read_text(encoding="utf-8"))["items"][0]["id"],
                1,
            )


class FeedbackTests(TestCase):
    def setUp(self):
        self.admin, self.a, self.b = [
            User.objects.create_user(n, first_name=n, is_staff=n == "Admin")
            for n in ("Admin", "Alice", "Bea")
        ]
        self.ca, self.cb, self.staff = Client(), Client(), Client()
        for c, u in [(self.ca, self.a), (self.cb, self.b), (self.staff, self.admin)]:
            c.force_login(u)
        self.collection = Collection.objects.create(name="Science", tags=["Chemistry"])
        self.item = Item.objects.create(
            collection=self.collection,
            kind="knowledge",
            text="Hydrogen and oxygen form water.",
        )
        self.card = Card.objects.create(target=ensure_default_target(self.item), content=CONTENT)
        self.item2 = Item.objects.create(
            collection=self.collection,
            kind="knowledge",
            text="Photosynthesis converts light into chemical energy.",
        )
        self.card2 = Card.objects.create(target=ensure_default_target(self.item2), content=CONTENT)
        self.scope = {"collections": [self.collection.pk]}

    def feedback(self, client, body):
        if "audio" in body:
            return client.post("/api/feedback", data=body)
        return post(client, "feedback", body)

    def speak(self, s, units=("complete", "complete"), env=None):
        with patch.dict(
            os.environ, {"VOICE_MODEL": "test-voice-model", **(env or {})}
        ), patch("arena.ai.request_json", return_value={"units": list(units)}):
            return self.ca.post(
                "/api/study/act",
                {
                    "id": s["id"],
                    "position": s["position"],
                    "action": "speak",
                    "elapsed": 5000,
                    "audio": wav_file(),
                },
            )

    def duel(self):
        pk = post(
            self.ca,
            "arena/enter",
            {**self.scope, "mode": "invite", "player": self.b.pk, "size": 1},
        ).json()["room"]
        post(self.cb, f"arena/{pk}/act", {"action": "accept"})
        self.assertEqual(Duel.objects.get(pk=pk).state, "ready")
        return pk

    def duel_stop(self, pk, client, number=1):
        return post(
            client,
            f"arena/{pk}/act",
            {
                "number": number,
                "action": "stop",
                "digest": hashlib.sha256(wav_file().read()).hexdigest(),
            },
        ).json()["submission"]

    def duel_upload(self, pk, client, sub, units=("complete", "complete")):
        with patch.dict(os.environ, {"VOICE_MODEL": "test-voice-model"}), patch(
            "arena.ai.request_json", return_value={"units": list(units)}
        ):
            client.post(
                f"/api/arena/{pk}/audio", {"submission": sub, "audio": wav_file()}
            )

    def settle(self, pk):
        Duel.objects.filter(pk=pk).update(
            clock=timezone.now() - timedelta(seconds=31)
        )
        self.ca.get(f"/api/arena/{pk}")

    def test_generation_meta_for_knowledge_passage_and_duel_snapshot(self):
        payloads = []

        def fake_request(role, messages):
            payload = json.loads(messages[1]["content"])
            payloads.append(payload)
            if payload["item"]["type"] == "passage":
                return {
                    "prompt": "___\nLine two",
                    "answers": ["Line one"],
                    "explanation": "x",
                }
            return {
                "prompt": "Combining ___ and ___ produces water.",
                "answers": ["hydrogen", "oxygen"],
                "explanation": "Elements form water.",
            }

        passage = Item.objects.create(
            collection=self.collection, kind="passage", text="Line one\nLine two"
        )
        Job.objects.create(item=passage, revision=passage.revision)
        Job.objects.create(item=self.item, revision=self.item.revision)
        with patch.dict(
            os.environ,
            {"CARD_MODEL": "test-card-model", "CARD_REASONING_EFFORT": "high"},
        ), patch("arena.ai.request_json", side_effect=fake_request):
            for _ in range(2):
                self.assertTrue(jobs.work_one())

        knowledge = Card.objects.get(target__item=self.item, active=True)
        self.assertEqual(
            set(knowledge.content), {"format", "prompt", "answers", "explanation"}
        )
        self.assertEqual(
            knowledge.meta,
            {
                "card_model": "test-card-model",
                "reasoning_effort": "high",
                "previous_prompt": CONTENT["prompt"],
                "dimension": "core",
                "selection_offset": payloads[1]["selection_offset"],
            },
        )
        legacy = Card.objects.filter(target__item=passage, active=True).first()
        self.assertEqual(
            set(legacy.content), {"format", "prompt", "answers", "explanation"}
        )
        self.assertEqual(
            legacy.meta,
            {
                "card_model": "test-card-model",
                "reasoning_effort": "high",
                "previous_prompt": None,
                "dimension": "recitation",
                "selection_offset": payloads[0]["selection_offset"],
            },
        )
        pk = self.duel()
        turn = Round.objects.get(duel_id=pk, number=1)
        self.assertEqual(turn.card_id, turn.target.cards.get(active=True).pk)
        self.assertEqual(turn.meta, turn.card.meta)

    def test_voice_grading_meta_and_audio_digest(self):
        s = post(self.ca, "study/start", self.scope).json()
        self.speak(s)
        review = Review.objects.get()
        self.assertEqual(
            review.audio_digest, hashlib.sha256(wav_file().read()).hexdigest()
        )
        self.assertEqual(
            review.meta,
            {
                "voice_model": "test-voice-model",
                "kind": "knowledge",
                "judge_mode": "semantic_cloze",
            },
        )
        # Forgot leaves no audio digest and no voice meta.
        s = post(self.ca, "study/start", self.scope).json()
        post(
            self.ca,
            "study/act",
            {"id": s["id"], "position": s["position"], "action": "forgot"},
        )
        forgot = Review.objects.exclude(pk=review.pk).get()
        self.assertEqual(forgot.audio_digest, "")
        self.assertEqual(forgot.meta, {})

    def test_duel_submission_meta_captured(self):
        pk = self.duel()
        for c in (self.ca, self.cb):
            post(c, f"arena/{pk}/act", {"action": "ready"})
        Duel.objects.filter(pk=pk).update(clock=timezone.now() - timedelta(seconds=1))
        sub = self.duel_stop(pk, self.ca)
        self.duel_upload(pk, self.ca, sub)
        self.assertEqual(
            Submission.objects.get(pk=sub).meta,
            {
                "voice_model": "test-voice-model",
                "kind": "knowledge",
                "judge_mode": "semantic_cloze",
            },
        )

    def test_study_question_feedback_front_and_back(self):
        s = post(self.ca, "study/start", self.scope).json()
        card_pk = Study.objects.get(user=self.a).cards[0]
        r = self.feedback(
            self.ca,
            {"scene": "study", "card_id": card_pk, "reasons": ["trivial_point"]},
        )
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["reported_reasons"], ["trivial_point"])
        fb = Feedback.objects.get()
        self.assertEqual((fb.scene, fb.reasons, fb.categories), ("study", ["trivial_point"], ["question"]))
        self.assertEqual(fb.reasons_csv, ",trivial_point,")
        self.assertEqual(fb.status, "open")
        self.assertIsNone(fb.resolved_at)
        self.assertEqual(fb.snapshot["item"]["id"], Card.objects.get(pk=card_pk).target.item_id)
        self.assertEqual(fb.snapshot["content"], CONTENT)
        self.assertEqual(fb.snapshot["meta"], Card.objects.get(pk=card_pk).meta)
        self.assertIsNone(fb.snapshot["review"])
        self.assertFalse(fb.audio_available)
        # Back after answering: supplemental reason via the review.
        post(
            self.ca,
            "study/act",
            {"id": s["id"], "position": s["position"], "action": "forgot"},
        )
        review = Review.objects.get()
        r = self.feedback(
            self.ca,
            {
                "scene": "study",
                "card_id": review.card_id,
                "review_id": review.pk,
                "reasons": ["too_many_blanks"],
            },
        )
        self.assertEqual(r.status_code, 200)
        self.assertEqual(
            r.json()["reported_reasons"], ["trivial_point", "too_many_blanks"]
        )

    def test_grading_feedback_persists_verified_wav_and_reuses_it(self):
        with tempfile.TemporaryDirectory() as tmp, override_settings(DATA=Path(tmp)):
            s = post(self.ca, "study/start", self.scope).json()
            self.speak(s)
            review = Review.objects.get()
            digest = hashlib.sha256(wav_file().read()).hexdigest()
            r = self.ca.post(
                "/api/feedback",
                {
                    "scene": "study",
                    "card_id": review.card_id,
                    "review_id": review.pk,
                    "reasons": "correct_marked_wrong",
                    "audio": wav_file(),
                },
            )
            self.assertEqual(r.status_code, 200)
            fb = Feedback.objects.get()
            folder = Path(tmp) / "feedback_audio"
            self.assertTrue(fb.audio_available)
            self.assertEqual(fb.audio_sha256, digest)
            self.assertEqual(fb.audio_path, (folder / fb.audio_path).name)
            self.assertTrue((folder / fb.audio_path).exists())
            self.assertEqual(fb.review, review)
            # Supplemental reason with the same recording reuses the stored file.
            r = self.ca.post(
                "/api/feedback",
                {
                    "scene": "study",
                    "card_id": review.card_id,
                    "reasons": "partial_should_be_correct,correct_marked_wrong",
                    "audio": wav_file(),
                },
            )
            self.assertEqual(r.status_code, 200)
            self.assertEqual(
                r.json()["reported_reasons"],
                ["correct_marked_wrong", "partial_should_be_correct"],
            )
            second = Feedback.objects.exclude(pk=fb.pk).get()
            self.assertEqual(second.audio_path, fb.audio_path)
            self.assertEqual(len(list(folder.iterdir())), 1)

    def test_grading_feedback_without_audio_is_degraded(self):
        s = post(self.ca, "study/start", self.scope).json()
        self.speak(s)
        review = Review.objects.get()
        r = self.feedback(
            self.ca,
            {
                "scene": "study",
                "card_id": review.card_id,
                "reasons": ["correct_marked_wrong"],
            },
        )
        self.assertEqual(r.status_code, 200)
        fb = Feedback.objects.get()
        self.assertFalse(fb.audio_available)
        self.assertEqual(fb.audio_path, "")
        self.assertEqual(fb.audio_sha256, "")
        # Implicit grading feedback links the review it was verified against
        # and freezes its full grading context.
        self.assertEqual(fb.review, review)
        self.assertEqual(
            fb.snapshot["review"],
            {
                "id": review.pk,
                "grade": review.grade,
                "units": review.units,
                "elapsed_ms": review.elapsed_ms,
                "at": review.at.isoformat(),
                "audio_digest": review.audio_digest,
                "meta": review.meta,
            },
        )

    def test_grading_feedback_requires_voice_graded_target(self):
        s = post(self.ca, "study/start", self.scope).json()
        self.speak(s)
        post(
            self.ca,
            "study/act",
            {"id": s["id"], "position": s["position"], "action": "next"},
        )
        post(
            self.ca,
            "study/act",
            {"id": s["id"], "position": 1, "action": "forgot"},
        )
        graded = Review.objects.exclude(grade="A").get()
        a_review = Review.objects.filter(grade="A").get()
        # Grading feedback on the voice-graded review is accepted.
        r = self.feedback(
            self.ca,
            {
                "scene": "study",
                "card_id": graded.card_id,
                "review_id": graded.pk,
                "reasons": ["correct_marked_wrong"],
            },
        )
        self.assertEqual(r.status_code, 200)
        # Grading feedback on a Forgot review is rejected.
        r = self.feedback(
            self.ca,
            {
                "scene": "study",
                "card_id": a_review.card_id,
                "review_id": a_review.pk,
                "reasons": ["correct_marked_wrong"],
            },
        )
        self.assertEqual(r.status_code, 409)
        # Grading feedback on an ungraded study front (session, no review) is rejected.
        post(self.cb, "study/start", self.scope)
        r = self.feedback(
            self.cb,
            {"scene": "study", "card_id": self.card2.pk, "reasons": ["correct_marked_wrong"]},
        )
        self.assertEqual(r.status_code, 409)
        # A review from another user cannot be referenced.
        r = self.feedback(
            self.cb,
            {
                "scene": "study",
                "card_id": graded.card_id,
                "review_id": graded.pk,
                "reasons": ["trivial_point"],
            },
        )
        self.assertEqual(r.status_code, 404)
        # Question-only feedback on a Forgot review stays allowed.
        r = self.feedback(
            self.ca,
            {"scene": "study", "card_id": a_review.card_id, "reasons": ["blank_too_long"]},
        )
        self.assertEqual(r.status_code, 200)

    def test_invalid_reasons_scenes_and_audio_rules(self):
        post(self.ca, "study/start", self.scope)
        for body in (
            {"scene": "study", "card_id": self.card.pk, "reasons": []},
            {"scene": "study", "card_id": self.card.pk, "reasons": ["unknown"]},
            {"scene": "study", "card_id": self.card.pk, "reasons": None},
            {"scene": "study", "card_id": self.card.pk, "reasons": "trivial_point"},
            {"scene": "study", "card_id": self.card.pk, "reasons": ["trivial_point", None]},
            {"scene": "study", "card_id": self.card.pk, "reasons": ["trivial_point", ""]},
            {"scene": "study", "card_id": self.card.pk, "reasons": ["trivial_point", 3]},
            {"scene": "bogus", "card_id": self.card.pk, "reasons": ["trivial_point"]},
            {"card_id": self.card.pk, "reasons": ["trivial_point"]},
        ):
            self.assertEqual(
                self.feedback(self.ca, body).status_code, 400, body
            )
        self.assertEqual(Feedback.objects.count(), 0)
        # Audio is rejected on question-only feedback.
        r = self.ca.post(
            "/api/feedback",
            {
                "scene": "study",
                "card_id": self.card.pk,
                "reasons": "trivial_point",
                "audio": wav_file(),
            },
        )
        self.assertEqual(r.status_code, 400)

    def test_duplicate_and_combined_reasons(self):
        s = post(self.ca, "study/start", self.scope).json()
        r = self.feedback(
            self.ca,
            {"scene": "study", "card_id": self.card.pk, "reasons": ["trivial_point"]},
        )
        self.assertEqual(r.status_code, 200)
        r = self.feedback(
            self.ca,
            {"scene": "study", "card_id": self.card.pk, "reasons": ["trivial_point"]},
        )
        self.assertEqual(r.status_code, 409)
        self.assertIn("already reported", r.json()["error"])
        # Supplemental submission of a new reason succeeds.
        r = self.feedback(
            self.ca,
            {"scene": "study", "card_id": self.card.pk, "reasons": ["blank_too_long"]},
        )
        self.assertEqual(r.status_code, 200)
        self.assertEqual(
            r.json()["reported_reasons"], ["trivial_point", "blank_too_long"]
        )
        # Question and grading reasons combine on a voice-graded target.
        self.speak(s)
        review = Review.objects.get()
        r = self.feedback(
            self.ca,
            {
                "scene": "study",
                "card_id": review.card_id,
                "reasons": ["too_many_blanks", "partial_should_be_correct"],
            },
        )
        self.assertEqual(r.status_code, 200)
        fb = Feedback.objects.get(reasons=["too_many_blanks", "partial_should_be_correct"])
        self.assertEqual(fb.categories, ["question", "grading"])
        self.assertEqual(fb.categories_csv, ",question,grading,")

    def test_audio_verification_rejects_tampered_and_corrupt_uploads(self):
        with tempfile.TemporaryDirectory() as tmp, override_settings(DATA=Path(tmp)):
            s = post(self.ca, "study/start", self.scope).json()
            self.speak(s)
            review = Review.objects.get()
            folder = Path(tmp) / "feedback_audio"
            # Valid WAV but different content than the graded recording.
            buf = io.BytesIO()
            with wave.open(buf, "wb") as f:
                f.setparams((1, 2, 16000, 0, "NONE", ""))
                f.writeframes(bytes(800))
            r = self.ca.post(
                "/api/feedback",
                {
                    "scene": "study",
                    "card_id": review.card_id,
                    "reasons": "correct_marked_wrong",
                    "audio": SimpleUploadedFile("x.wav", buf.getvalue(), "audio/wav"),
                },
            )
            self.assertEqual(r.status_code, 409)
            # Corrupted non-WAV payload.
            r = self.ca.post(
                "/api/feedback",
                {
                    "scene": "study",
                    "card_id": review.card_id,
                    "reasons": "correct_marked_wrong",
                    "audio": SimpleUploadedFile("x.wav", b"not a wav", "audio/wav"),
                },
            )
            self.assertEqual(r.status_code, 400)
            self.assertEqual(list(folder.glob("*")) if folder.exists() else [], [])

    def test_duel_feedback_states_participants_and_evidence(self):
        with tempfile.TemporaryDirectory() as tmp, override_settings(DATA=Path(tmp)):
            pk = post(
                self.ca,
                "arena/enter",
                {**self.scope, "mode": "invite", "player": self.b.pk, "size": 1},
            ).json()["room"]
            # invited
            self.assertEqual(
                self.feedback(
                    self.ca,
                    {"scene": "duel", "duel_id": pk, "round_number": 1, "reasons": ["trivial_point"]},
                ).status_code,
                409,
            )
            post(self.cb, f"arena/{pk}/act", {"action": "accept"})
            # ready immediately after accepting an invite
            self.assertEqual(Duel.objects.get(pk=pk).state, "ready")
            self.assertEqual(
                self.feedback(
                    self.ca,
                    {"scene": "duel", "duel_id": pk, "round_number": 1, "reasons": ["trivial_point"]},
                ).status_code,
                409,
            )
            for c in (self.ca, self.cb):
                post(c, f"arena/{pk}/act", {"action": "ready"})
            Duel.objects.filter(pk=pk).update(
                clock=timezone.now() - timedelta(seconds=1)
            )
            # playing
            self.assertEqual(
                self.feedback(
                    self.ca,
                    {"scene": "duel", "duel_id": pk, "round_number": 1, "reasons": ["trivial_point"]},
                ).status_code,
                409,
            )
            # Only Alice submits voice; Bea never records.
            sub = self.duel_stop(pk, self.ca)
            self.duel_upload(pk, self.ca, sub)
            self.settle(pk)
            # Bea has no voice submission, so grading reasons are rejected.
            r = self.feedback(
                self.cb,
                {"scene": "duel", "duel_id": pk, "round_number": 1, "reasons": ["correct_marked_wrong"]},
            )
            self.assertEqual(r.status_code, 409)
            # Question feedback without voice stays allowed and stores evidence.
            r = self.feedback(
                self.cb,
                {"scene": "duel", "duel_id": pk, "round_number": 1, "reasons": ["blank_too_long"]},
            )
            self.assertEqual(r.status_code, 200)
            fb = Feedback.objects.get()
            self.assertEqual(fb.duel_id, pk)
            self.assertEqual(fb.round.duel_id, pk)
            round_snapshot = fb.snapshot["round"]
            self.assertEqual(round_snapshot["outcome"], "point")
            self.assertEqual(round_snapshot["winner_id"], self.a.pk)
            self.assertEqual(len(round_snapshot["submissions"]), 1)
            self.assertEqual(round_snapshot["submissions"][0]["status"], "correct")
            self.assertEqual(fb.snapshot["item"]["id"], fb.round.target.item_id)
            self.assertEqual(fb.snapshot["duel_state"], "finished")
            # Alice's verified recording is persisted for her grading feedback.
            r = self.ca.post(
                "/api/feedback",
                {
                    "scene": "duel",
                    "duel_id": pk,
                    "round_number": 1,
                    "reasons": "correct_marked_wrong",
                    "audio": wav_file(),
                },
            )
            self.assertEqual(r.status_code, 200)
            audio_fb = Feedback.objects.exclude(pk=fb.pk).get()
            self.assertTrue(audio_fb.audio_available)
            self.assertEqual(
                audio_fb.audio_sha256, hashlib.sha256(wav_file().read()).hexdigest()
            )
            self.assertEqual(audio_fb.submission_id, sub)
            self.assertEqual(
                audio_fb.snapshot["round"]["submissions"][0]["meta"],
                {
                    "voice_model": "test-voice-model",
                    "kind": "knowledge",
                    "judge_mode": "semantic_cloze",
                },
            )
            # Non-participants cannot see or report the match.
            self.assertEqual(
                self.feedback(
                    self.staff,
                    {"scene": "duel", "duel_id": pk, "round_number": 1, "reasons": ["trivial_point"]},
                ).status_code,
                404,
            )


    def test_storage_failure_leaves_no_temp_or_published_files(self):
        with tempfile.TemporaryDirectory() as tmp, override_settings(DATA=Path(tmp)):
            s = post(self.ca, "study/start", self.scope).json()
            self.speak(s)
            review = Review.objects.get()
            folder = Path(tmp) / "feedback_audio"
            with patch(
                "arena.feedback.os.replace", side_effect=OSError("disk full")
            ):
                with self.assertRaises(OSError):
                    self.ca.post(
                        "/api/feedback",
                        {
                            "scene": "study",
                            "card_id": review.card_id,
                            "reasons": "correct_marked_wrong",
                            "audio": wav_file(),
                        },
                    )
            # Rollback plus temp cleanup: no row and no file, published or not.
            self.assertEqual(Feedback.objects.count(), 0)
            self.assertEqual(list(folder.glob("*")) if folder.exists() else [], [])
            # A later attempt succeeds cleanly.
            r = self.ca.post(
                "/api/feedback",
                {
                    "scene": "study",
                    "card_id": review.card_id,
                    "reasons": "correct_marked_wrong",
                    "audio": wav_file(),
                },
            )
            self.assertEqual(r.status_code, 200)
            self.assertEqual(len(list(folder.iterdir())), 1)

    def test_audio_not_retained_when_only_question_reasons_survive(self):
        with tempfile.TemporaryDirectory() as tmp, override_settings(DATA=Path(tmp)):
            s = post(self.ca, "study/start", self.scope).json()
            self.speak(s)
            review = Review.objects.get()
            folder = Path(tmp) / "feedback_audio"
            r = self.feedback(
                self.ca,
                {
                    "scene": "study",
                    "card_id": review.card_id,
                    "reasons": ["correct_marked_wrong"],
                },
            )
            self.assertEqual(r.status_code, 200)
            # The grading reason is a duplicate now, so the verified recording
            # must not be written or linked to the question-only row.
            r = self.ca.post(
                "/api/feedback",
                {
                    "scene": "study",
                    "card_id": review.card_id,
                    "reasons": "correct_marked_wrong,blank_too_long",
                    "audio": wav_file(),
                },
            )
            self.assertEqual(r.status_code, 200)
            self.assertEqual(
                r.json()["reported_reasons"], ["blank_too_long", "correct_marked_wrong"]
            )
            fb = Feedback.objects.exclude(reasons=["correct_marked_wrong"]).get()
            self.assertEqual(fb.reasons, ["blank_too_long"])
            self.assertFalse(fb.audio_available)
            self.assertEqual(fb.audio_path, "")
            self.assertEqual(fb.audio_sha256, "")
            self.assertEqual(list(folder.glob("*")) if folder.exists() else [], [])


    def test_question_feedback_on_returning_front_stays_unlinked(self):
        # A first session leaves one voice review behind on its front card.
        s = post(self.ca, "study/start", self.scope).json()
        self.speak(s)
        review = Review.objects.get()
        # Backdate only that card's progress and restart with count=1: it is
        # then the sole due card, so session shuffling cannot serve a
        # different card first.
        Progress.objects.filter(user=self.a, target=review.card.target).update(
            due=timezone.now() - timedelta(days=1)
        )
        s2 = post(self.ca, "study/start", {**self.scope, "count": 1}).json()
        card_pk = Study.objects.get(user=self.a).cards[0]
        self.assertEqual(card_pk, review.card_id)
        self.assertIsNone(s2["back"])
        r = self.feedback(
            self.ca,
            {"scene": "study", "card_id": card_pk, "reasons": ["trivial_point"]},
        )
        self.assertEqual(r.status_code, 200)
        fb = Feedback.objects.get()
        # Question-only feedback on an unanswered front must not attach the
        # older voice review as evidence.
        self.assertIsNone(fb.review)
        self.assertIsNone(fb.snapshot["review"])

    def test_snapshot_exposes_card_review_and_reported_reasons(self):
        s = post(self.ca, "study/start", self.scope).json()
        card_pk = s["card_id"]
        self.assertEqual(s["reported_reasons"], [])
        self.assertNotIn("review_id", s)
        self.assertNotIn("can_grade_feedback", s)
        # Question feedback on the front shows up on reload.
        r = self.feedback(
            self.ca, {"scene": "study", "card_id": card_pk, "reasons": ["blank_too_long"]}
        )
        self.assertEqual(r.status_code, 200)
        current = self.ca.get("/api/study/current").json()
        self.assertEqual(current["card_id"], card_pk)
        self.assertEqual(current["reported_reasons"], ["blank_too_long"])
        # A Speak back exposes its review and grading eligibility.
        self.speak(s)
        review = Review.objects.get()
        back = self.ca.get("/api/study/current").json()
        self.assertEqual(back["review_id"], review.pk)
        self.assertTrue(back["can_grade_feedback"])
        # Supplemental reasons merge and stay in the preset reason order.
        r = self.feedback(
            self.ca,
            {
                "scene": "study",
                "card_id": card_pk,
                "review_id": review.pk,
                "reasons": ["correct_marked_wrong", "trivial_point"],
            },
        )
        self.assertEqual(r.status_code, 200)
        back = self.ca.get("/api/study/current").json()
        self.assertEqual(
            back["reported_reasons"],
            ["trivial_point", "blank_too_long", "correct_marked_wrong"],
        )
        # A Forgot back keeps review_id but hides grading eligibility.
        r = post(
            self.ca,
            "study/act",
            {"id": s["id"], "position": s["position"], "action": "next"},
        )
        forgot = post(
            self.ca,
            "study/act",
            {"id": s["id"], "position": r.json()["position"], "action": "forgot"},
        ).json()
        self.assertEqual(forgot["review_id"], Review.objects.latest("pk").pk)
        self.assertFalse(forgot["can_grade_feedback"])
        self.assertEqual(forgot["reported_reasons"], [])

    def test_current_resolves_legacy_result_saved_without_review_id(self):
        s = post(self.ca, "study/start", self.scope).json()
        self.speak(s)
        review = Review.objects.get()
        # Rows saved before the drawer existed carry no review_id key.
        legacy = dict(Study.objects.get(user=self.a).result)
        legacy.pop("review_id")
        Study.objects.filter(user=self.a).update(result=legacy)
        back = self.ca.get("/api/study/current").json()
        self.assertEqual(back["review_id"], review.pk)
        self.assertTrue(back["can_grade_feedback"])
        # Advancing still works from a legacy back.
        r = post(
            self.ca, "study/act", {"id": s["id"], "position": s["position"], "action": "next"}
        )
        self.assertEqual(r.status_code, 200)
        self.assertIsNone(r.json()["back"])
        # A legacy Forgot back resolves its A-grade review but stays question-only.
        post(
            self.ca,
            "study/act",
            {"id": s["id"], "position": r.json()["position"], "action": "forgot"},
        )
        legacy_forgot = dict(Study.objects.get(user=self.a).result)
        legacy_forgot.pop("review_id")
        Study.objects.filter(user=self.a).update(result=legacy_forgot)
        back = self.ca.get("/api/study/current").json()
        self.assertEqual(back["review_id"], Review.objects.latest("pk").pk)
        self.assertFalse(back["can_grade_feedback"])
        # With no resolvable review at all, the back still loads for Next and
        # question feedback.
        Review.objects.all().delete()
        Study.objects.filter(user=self.a).update(result=legacy)
        back = self.ca.get("/api/study/current").json()
        self.assertIsNotNone(back["back"])
        self.assertNotIn("review_id", back)
        self.assertFalse(back["can_grade_feedback"])
        r = post(
            self.ca,
            "study/act",
            {
                "id": s["id"],
                "position": Study.objects.get(user=self.a).position,
                "action": "next",
            },
        )
        self.assertEqual(r.status_code, 200)

    def test_late_speak_does_not_claim_audio_for_existing_review(self):
        s = post(self.ca, "study/start", self.scope).json()
        self.speak(s)
        review = Review.objects.get()
        digest = review.audio_digest
        # A second view already graded this session: the late Speak upload did
        # not produce the returned review, so it must not promise its audio.
        r = self.speak(s)
        self.assertEqual(r.status_code, 200)
        data = r.json()
        self.assertFalse(data["audio_accepted"])
        self.assertEqual(data["review_id"], review.pk)
        self.assertEqual(Review.objects.count(), 1)
        self.assertEqual(Review.objects.get().audio_digest, digest)
        # A fresh grading run still confirms its own upload.
        nxt = post(
            self.ca, "study/act", {"id": s["id"], "position": data["position"], "action": "next"}
        ).json()
        fresh = self.speak(nxt).json()
        self.assertTrue(fresh["audio_accepted"])
        self.assertEqual(fresh["review_id"], Review.objects.latest("pk").pk)

    def test_feedback_submission_preserves_progress_and_grades(self):
        s = post(self.ca, "study/start", self.scope).json()
        self.speak(s)
        review = Review.objects.get()
        progress = Progress.objects.get(user=self.a, target=review.card.target)
        memory, due, grade = progress.memory, progress.due, review.grade
        r = self.feedback(
            self.ca,
            {
                "scene": "study",
                "card_id": review.card_id,
                "review_id": review.pk,
                "reasons": "correct_marked_wrong,blank_too_long",
                "audio": wav_file(),
            },
        )
        self.assertEqual(r.status_code, 200)
        progress.refresh_from_db()
        self.assertEqual(progress.memory, memory)
        self.assertEqual(progress.due, due)
        review.refresh_from_db()
        self.assertEqual(review.grade, grade)

    def test_snapshot_is_immutable_after_item_edit(self):
        post(self.ca, "study/start", self.scope)
        r = self.feedback(
            self.ca,
            {"scene": "study", "card_id": self.card.pk, "reasons": ["trivial_point"]},
        )
        self.assertEqual(r.status_code, 200)
        Item.objects.filter(pk=self.item.pk).update(
            text="Edited text", title="New title", revision=9
        )
        fb = Feedback.objects.get()
        self.assertEqual(fb.snapshot["item"]["text"], "Hydrogen and oxygen form water.")
        self.assertEqual(fb.snapshot["item"]["revision"], 1)
        self.assertEqual(fb.snapshot["item"]["title"], "")

    def test_legacy_rows_still_accept_feedback(self):
        legacy = Review.objects.create(
            user=self.a,
            card=self.card,
            grade="C",
            units=["partial"],
            elapsed_ms=1000,
            at=timezone.now(),
        )
        r = self.feedback(
            self.ca,
            {
                "scene": "study",
                "card_id": self.card.pk,
                "review_id": legacy.pk,
                "reasons": ["partial_should_be_correct"],
            },
        )
        self.assertEqual(r.status_code, 200)
        fb = Feedback.objects.get()
        self.assertEqual(fb.snapshot["review"]["grade"], "C")
        self.assertEqual(fb.snapshot["review"]["audio_digest"], "")
        self.assertFalse(fb.audio_available)
        # Grading audio cannot be verified against a legacy review without a digest.
        r = self.ca.post(
            "/api/feedback",
            {
                "scene": "study",
                "card_id": self.card.pk,
                "reasons": "correct_marked_wrong",
                "audio": wav_file(),
            },
        )
        self.assertEqual(r.status_code, 400)

    def duel_reveal(self, size=1):
        """Drive a duel to the settled reveal of round 1 (future clock)."""
        pk = post(
            self.ca,
            "arena/enter",
            {**self.scope, "mode": "invite", "player": self.b.pk, "size": size},
        ).json()["room"]
        post(self.cb, f"arena/{pk}/act", {"action": "accept"})
        self.assertEqual(Duel.objects.get(pk=pk).state, "ready")
        for c in (self.ca, self.cb):
            post(c, f"arena/{pk}/act", {"action": "ready"})
        Duel.objects.filter(pk=pk).update(
            clock=timezone.now() - timedelta(seconds=1)
        )
        sub = self.duel_stop(pk, self.ca)
        self.duel_upload(pk, self.ca, sub)
        duel = Duel.objects.get(pk=pk)
        self.assertEqual(duel.state, "reveal")
        return pk

    def test_reveal_payload_reports_pause_and_feedback_fields(self):
        pk = self.duel_reveal()
        data = self.ca.get(f"/api/arena/{pk}").json()
        self.assertIn("round_id", data)
        self.assertIsNotNone(data["submission_id"])
        self.assertEqual(data["reported_reasons"], [])
        self.assertFalse(data["pause"]["me_paused"])
        self.assertFalse(data["pause"]["opponent_paused"])
        self.assertIsNone(data["pause"]["cap_at"])
        self.assertFalse(data["pause"]["resuming"])
        self.assertEqual(data["pause"]["me_remaining_ms"], 60000)
        # Alice's submission is graded, so the reveal drawer may offer
        # grading chips; Bea never recorded and gets none.
        self.assertTrue(data["gradable"])
        # Bea never recorded: no submission and no grading chips server-side.
        other = self.cb.get(f"/api/arena/{pk}").json()
        self.assertIsNone(other["submission_id"])
        self.assertFalse(other["gradable"])

    def test_feedback_pause_halts_reveal_and_resume_buffer(self):
        pk = self.duel_reveal(size=2)
        duel = Duel.objects.get(pk=pk)
        data = post(
            self.ca,
            f"arena/{pk}/act",
            {"action": "feedback_pause", "number": duel.number},
        ).json()
        self.assertTrue(data["pause"]["me_paused"])
        self.assertFalse(data["pause"]["opponent_paused"])
        self.assertIsNotNone(data["pause"]["cap_at"])
        # Past the original 6s window both the room poll and the worker hold.
        Duel.objects.filter(pk=pk).update(
            clock=timezone.now() - timedelta(seconds=60)
        )
        self.ca.get(f"/api/arena/{pk}")
        maintain_rooms()
        duel.refresh_from_db()
        self.assertEqual(duel.state, "reveal")
        self.assertEqual(duel.number, 1)
        # The opponent may pause concurrently and sees Alice's pause.
        other = post(
            self.cb,
            f"arena/{pk}/act",
            {"action": "feedback_pause", "number": duel.number},
        ).json()
        self.assertTrue(other["pause"]["me_paused"])
        self.assertTrue(other["pause"]["opponent_paused"])
        # Alice resuming does not advance while Bea is still paused.
        post(
            self.ca,
            f"arena/{pk}/act",
            {"action": "feedback_resume", "number": duel.number},
        )
        duel.refresh_from_db()
        self.assertEqual(duel.state, "reveal")
        self.assertIsNone(duel.pause_a_since)
        self.assertGreater(duel.pause_a_used_ms, 0)
        self.assertFalse(duel.reveal_resuming)
        self.assertIsNotNone(duel.pause_b_since)
        # Bea resuming schedules the shared 3s resume buffer.
        data = post(
            self.cb,
            f"arena/{pk}/act",
            {"action": "feedback_resume", "number": duel.number},
        ).json()
        duel.refresh_from_db()
        self.assertTrue(duel.reveal_resuming)
        self.assertTrue(data["pause"]["resuming"])
        self.assertFalse(data["pause"]["me_paused"])
        self.assertGreater(duel.clock, timezone.now())
        # Past the buffer the match moves to round 2 with fresh budgets.
        Duel.objects.filter(pk=pk).update(
            clock=timezone.now() - timedelta(seconds=1)
        )
        self.ca.get(f"/api/arena/{pk}")
        duel.refresh_from_db()
        self.assertEqual(duel.state, "playing")
        self.assertEqual(duel.number, 2)
        self.assertEqual(duel.pause_a_used_ms, 0)
        self.assertEqual(duel.pause_b_used_ms, 0)
        self.assertFalse(duel.reveal_resuming)

    def test_pause_budget_is_cumulative_and_capped_per_round(self):
        pk = self.duel_reveal(size=2)
        post(self.ca, f"arena/{pk}/act", {"action": "feedback_pause", "number": 1})
        # Ten seconds of pause pass, then Alice releases.
        Duel.objects.filter(pk=pk).update(
            pause_a_since=timezone.now() - timedelta(seconds=10)
        )
        post(self.ca, f"arena/{pk}/act", {"action": "feedback_resume", "number": 1})
        duel = Duel.objects.get(pk=pk)
        self.assertAlmostEqual(duel.pause_a_used_ms, 10000, delta=1500)
        # Re-pausing only leaves ~50s of cap for this round.
        post(self.ca, f"arena/{pk}/act", {"action": "feedback_pause", "number": 1})
        duel.refresh_from_db()
        cap = duel.pause_a_since + timedelta(
            milliseconds=60000 - duel.pause_a_used_ms
        )
        self.assertLess(cap, timezone.now() + timedelta(seconds=52))
        self.assertGreater(cap, timezone.now() + timedelta(seconds=48))

    def test_pause_cap_60s_auto_releases_disconnected_player(self):
        pk = self.duel_reveal()
        post(self.ca, f"arena/{pk}/act", {"action": "feedback_pause", "number": 1})
        # Alice disconnects; the worker releases her expired cap.
        Duel.objects.filter(pk=pk).update(
            pause_a_since=timezone.now() - timedelta(seconds=61)
        )
        maintain_rooms()
        duel = Duel.objects.get(pk=pk)
        self.assertEqual(duel.pause_a_used_ms, 60000)
        self.assertIsNone(duel.pause_a_since)
        self.assertTrue(duel.reveal_resuming)
        # The exhausted budget rejects a new pause on the same round.
        r = post(self.ca, f"arena/{pk}/act", {"action": "feedback_pause", "number": 1})
        self.assertEqual(r.status_code, 409)
        self.assertEqual(r.json()["error"], "Your pause budget for this round is used up.")
        # The scheduled buffer then advances the finished match cleanly.
        Duel.objects.filter(pk=pk).update(
            clock=timezone.now() - timedelta(seconds=1)
        )
        self.ca.get(f"/api/arena/{pk}")
        duel.refresh_from_db()
        self.assertEqual(duel.state, "finished")

    def test_feedback_submit_releases_reveal_pause(self):
        pk = self.duel_reveal(size=2)
        post(self.ca, f"arena/{pk}/act", {"action": "feedback_pause", "number": 1})
        r = self.feedback(
            self.ca,
            {"scene": "duel", "duel_id": pk, "round_number": 1, "reasons": ["trivial_point"]},
        )
        self.assertEqual(r.status_code, 200)
        duel = Duel.objects.get(pk=pk)
        self.assertIsNone(duel.pause_a_since)
        self.assertTrue(duel.reveal_resuming)
        # The room resumes into round 2 after the buffer.
        Duel.objects.filter(pk=pk).update(
            clock=timezone.now() - timedelta(seconds=1)
        )
        self.ca.get(f"/api/arena/{pk}")
        duel.refresh_from_db()
        self.assertEqual(duel.state, "playing")
        self.assertEqual(duel.number, 2)

    def test_release_is_atomic_and_report_scoped_to_its_round(self):
        from . import duels

        pk = self.duel_reveal(size=2)
        # Both players pause, then both submit: each submit runs in its own
        # write transaction and releases only its own side, and the shared
        # 3s buffer is scheduled exactly once (by the last release).
        post(self.ca, f"arena/{pk}/act", {"action": "feedback_pause", "number": 1})
        post(self.cb, f"arena/{pk}/act", {"action": "feedback_pause", "number": 1})
        Duel.objects.filter(pk=pk).update(
            pause_a_since=timezone.now() - timedelta(seconds=10),
            pause_b_since=timezone.now() - timedelta(seconds=10),
        )
        stale = Duel.objects.get(pk=pk)
        r1 = self.feedback(
            self.ca,
            {"scene": "duel", "duel_id": pk, "round_number": 1, "reasons": ["trivial_point"]},
        )
        r2 = self.feedback(
            self.cb,
            {
                "scene": "duel",
                "duel_id": pk,
                "round_number": 1,
                "reasons": ["too_many_blanks"],
            },
        )
        self.assertEqual(r1.status_code, 200)
        self.assertEqual(r2.status_code, 200)
        duel = Duel.objects.get(pk=pk)
        self.assertIsNone(duel.pause_a_since)
        self.assertIsNone(duel.pause_b_since)
        self.assertTrue(duel.reveal_resuming)
        # Each side settled its own elapsed pause, never the other's.
        self.assertAlmostEqual(duel.pause_a_used_ms, 10000, delta=1500)
        self.assertAlmostEqual(duel.pause_b_used_ms, 10000, delta=1500)
        self.assertGreater(duel.clock, timezone.now())
        self.assertLess(duel.clock, timezone.now() + timedelta(seconds=4))
        # A stale instance re-releasing must not double-count the budget.
        used = duel.pause_a_used_ms
        duels.release_pause(stale, self.a, round_number=1)
        duel.refresh_from_db()
        self.assertEqual(duel.pause_a_used_ms, used)
        # Both clients see the same shared payload after the releases.
        mine = self.ca.get(f"/api/arena/{pk}").json()["pause"]
        theirs = self.cb.get(f"/api/arena/{pk}").json()["pause"]
        self.assertTrue(mine["resuming"])
        self.assertTrue(theirs["resuming"])

    def test_report_for_earlier_round_does_not_release_current_reveal(self):
        pk = self.duel_reveal(size=2)
        # Settle round 1 with a report, then reach round 2's reveal and pause.
        r = self.feedback(
            self.ca,
            {"scene": "duel", "duel_id": pk, "round_number": 1, "reasons": ["trivial_point"]},
        )
        self.assertEqual(r.status_code, 200)
        Duel.objects.filter(pk=pk).update(clock=timezone.now() - timedelta(seconds=1))
        self.ca.get(f"/api/arena/{pk}")
        sub = self.duel_stop(pk, self.ca, number=2)
        self.duel_upload(pk, self.ca, sub)
        duel = Duel.objects.get(pk=pk)
        self.assertEqual((duel.state, duel.number), ("reveal", 2))
        post(self.ca, f"arena/{pk}/act", {"action": "feedback_pause", "number": 2})
        paused = Duel.objects.get(pk=pk)
        since, clock = paused.pause_a_since, paused.clock
        self.assertIsNotNone(since)
        # A late report for round 1 must not unpause round 2's reveal.
        r = self.feedback(
            self.ca,
            {
                "scene": "duel",
                "duel_id": pk,
                "round_number": 1,
                "reasons": ["correct_marked_wrong"],
            },
        )
        self.assertEqual(r.status_code, 200)
        duel.refresh_from_db()
        self.assertEqual(duel.pause_a_since, since)
        self.assertEqual(duel.clock, clock)
        self.assertFalse(duel.reveal_resuming)

    def test_reveal_pause_payload_shows_shared_cap_to_both_players(self):
        pk = self.duel_reveal(size=2)
        post(self.ca, f"arena/{pk}/act", {"action": "feedback_pause", "number": 1})
        Duel.objects.filter(pk=pk).update(
            pause_a_since=timezone.now() - timedelta(seconds=10)
        )
        post(self.cb, f"arena/{pk}/act", {"action": "feedback_pause", "number": 1})
        mine = self.ca.get(f"/api/arena/{pk}").json()["pause"]
        theirs = self.cb.get(f"/api/arena/{pk}").json()["pause"]
        # Both clients see the same shared cap: the latest active cap ends
        # the shared pause (Bea paused later, so her cap is the shared end).
        self.assertTrue(mine["me_paused"])
        self.assertTrue(mine["opponent_paused"])
        self.assertTrue(theirs["me_paused"])
        self.assertTrue(theirs["opponent_paused"])
        a_cap = timezone.datetime.fromisoformat(mine["cap_at"])
        b_cap = timezone.datetime.fromisoformat(theirs["cap_at"])
        self.assertAlmostEqual(a_cap.timestamp(), b_cap.timestamp(), delta=2)
        self.assertGreater(a_cap, timezone.now() + timedelta(seconds=55))
        # The personal budgets stay separate: ~50s for Alice, ~60s for Bea.
        self.assertAlmostEqual(mine["me_remaining_ms"], 50000, delta=2000)
        self.assertAlmostEqual(theirs["me_remaining_ms"], 60000, delta=2000)

    def test_pause_rejections_on_wrong_state_round_or_player(self):
        pk = self.duel()
        # The ready-check window rejects pauses too.
        r = post(self.cb, f"arena/{pk}/act", {"action": "feedback_pause", "number": 1})
        self.assertEqual(r.status_code, 409)
        self.assertEqual(r.json()["error"], "Feedback is available after the match ends.")
        self.assertEqual(Duel.objects.get(pk=pk).state, "ready")
        # 30s playing window: no pause.
        for c in (self.ca, self.cb):
            post(c, f"arena/{pk}/act", {"action": "ready"})
        Duel.objects.filter(pk=pk).update(
            clock=timezone.now() - timedelta(seconds=1)
        )
        self.ca.get(f"/api/arena/{pk}")
        duel = Duel.objects.get(pk=pk)
        self.assertEqual(duel.state, "playing")
        r = post(self.ca, f"arena/{pk}/act", {"action": "feedback_pause", "number": 1})
        self.assertEqual(r.status_code, 409)
        self.assertEqual(r.json()["error"], "Feedback is available after the match ends.")
        # Settled reveal, wrong round number.
        sub = self.duel_stop(pk, self.ca)
        self.duel_upload(pk, self.ca, sub)
        r = post(self.ca, f"arena/{pk}/act", {"action": "feedback_pause", "number": 2})
        self.assertEqual(r.status_code, 409)
        # Non-participants are not in the room at all.
        r = post(self.staff, f"arena/{pk}/act", {"action": "feedback_pause", "number": 1})
        self.assertEqual(r.status_code, 404)
        # A pause racing a finished reveal is rejected with the same notice.
        Duel.objects.filter(pk=pk).update(
            clock=timezone.now() - timedelta(seconds=1)
        )
        self.ca.get(f"/api/arena/{pk}")
        self.assertEqual(Duel.objects.get(pk=pk).state, "finished")
        r = post(self.ca, f"arena/{pk}/act", {"action": "feedback_pause", "number": 1})
        self.assertEqual(r.status_code, 409)

    def test_finished_room_data_rounds_and_post_match_feedback(self):
        with tempfile.TemporaryDirectory() as tmp, override_settings(DATA=Path(tmp)):
            pk = self.duel_reveal()
            Duel.objects.filter(pk=pk).update(
                clock=timezone.now() - timedelta(seconds=1)
            )
            data = self.ca.get(f"/api/arena/{pk}").json()
            self.assertEqual(data["state"], "finished")
            self.assertEqual(len(data["rounds"]), 1)
            row = data["rounds"][0]
            self.assertEqual(row["number"], 1)
            self.assertEqual(row["outcome"], "point")
            self.assertEqual(row["point"], self.a.pk)
            self.assertEqual(row["status"], "correct")
            self.assertIsNone(row["opponent_status"])
            self.assertEqual(row["winner_status"], "correct")
            self.assertEqual(row["units"], ["complete", "complete"])
            self.assertIsNotNone(row["submission_id"])
            self.assertTrue(row["gradable"])
            self.assertIn("Water forms from", row["prompt"])
            self.assertEqual(row["reported_reasons"], [])
            # Existing top-level finished fields stay for compatibility.
            self.assertEqual(data["outcome"], "point")
            self.assertEqual(data["back"]["prompt"], row["back"]["prompt"])
            # Post-match grading feedback attaches the verified round WAV.
            r = self.ca.post(
                "/api/feedback",
                {
                    "scene": "duel",
                    "duel_id": pk,
                    "round_id": row["round_id"],
                    "reasons": "correct_marked_wrong",
                    "audio": wav_file(),
                },
            )
            self.assertEqual(r.status_code, 200)
            fb = Feedback.objects.get()
            self.assertTrue(fb.audio_available)
            # The finished payload reflects the reported reasons per round.
            data = self.ca.get(f"/api/arena/{pk}").json()
            self.assertEqual(
                data["rounds"][0]["reported_reasons"], ["correct_marked_wrong"]
            )

    def test_finished_payload_gates_grading_on_graded_submission(self):
        pk = self.duel_reveal()
        Duel.objects.filter(pk=pk).update(clock=timezone.now() - timedelta(seconds=1))
        data = self.ca.get(f"/api/arena/{pk}").json()
        self.assertTrue(data["rounds"][0]["gradable"])
        # A stopped-but-missed upload leaves a submission row that never
        # graded: the finished drawer must not offer grading feedback.
        Submission.objects.update(status="upload")
        data = self.ca.get(f"/api/arena/{pk}").json()
        self.assertFalse(data["rounds"][0]["gradable"])
        r = self.ca.post(
            "/api/feedback",
            {
                "scene": "duel",
                "duel_id": pk,
                "round_id": data["rounds"][0]["round_id"],
                "reasons": "correct_marked_wrong",
            },
        )
        self.assertEqual(r.status_code, 409)
        self.assertEqual(
            r.json()["error"], "Grading feedback needs your graded voice submission."
        )
        # Question feedback stays available for the ungraded attempt.
        r = self.ca.post(
            "/api/feedback",
            {
                "scene": "duel",
                "duel_id": pk,
                "round_id": data["rounds"][0]["round_id"],
                "reasons": "trivial_point",
            },
        )
        self.assertEqual(r.status_code, 200)

class AdminFeedbackTests(TestCase):
    def setUp(self):
        self.admin, self.a = [
            User.objects.create_user(n, first_name=n, is_staff=n == "Admin")
            for n in ("Admin", "Alice")
        ]
        self.staff, self.student, self.anon = Client(), Client(), Client()
        self.staff.force_login(self.admin)
        self.student.force_login(self.a)
        collection = Collection.objects.create(name="Science", tags=[])
        item = Item.objects.create(
            collection=collection, kind="knowledge", text="Hydrogen and oxygen form water."
        )
        self.card = Card.objects.create(target=ensure_default_target(item), content=CONTENT)

    def row(self, **kw):
        reasons = kw.pop("reasons", ["trivial_point"])
        categories = kw.pop("categories", sorted({REASON_CATEGORY[r] for r in reasons}))
        return Feedback.objects.create(
            user=kw.pop("user", self.a),
            item=kw.pop("item", self.card.target.item),
            scene=kw.pop("scene", "study"),
            card=kw.pop("card", self.card),
            reasons=reasons,
            categories=categories,
            categories_csv="," + ",".join(categories) + ",",
            reasons_csv="," + ",".join(reasons) + ",",
            snapshot=kw.pop(
                "snapshot",
                {
                    "scene": "study",
                    "item": {"text": "Hydrogen and oxygen form water."},
                    "content": CONTENT,
                },
            ),
            **kw,
        )

    def get(self, path):
        return self.staff.get("/api/" + path)

    def test_permission_matrix_blocks_anonymous_and_students(self):
        fb = self.row()
        audio = self.row(
            reasons=["correct_marked_wrong"], audio_path="x.wav", audio_available=True
        )
        for client in (self.anon, self.student):
            self.assertEqual(client.get("/api/admin/feedback").status_code, 403 if client is self.student else 401)
            self.assertEqual(
                post(client, f"admin/feedback/{fb.pk}/status", {"status": "resolved"}).status_code,
                403 if client is self.student else 401,
            )
            self.assertEqual(
                client.get(f"/api/admin/feedback/{audio.pk}/audio").status_code,
                403 if client is self.student else 401,
            )
        self.assertEqual(self.get("admin/feedback").status_code, 200)
        self.assertEqual(
            post(self.staff, f"admin/feedback/{fb.pk}/status", {"status": "resolved"}).status_code,
            200,
        )
        # The audio view also rejects wrong methods for staff.
        self.assertEqual(
            self.staff.post(f"/api/admin/feedback/{audio.pk}/audio").status_code, 405
        )
        # And a staff request for audio that is missing on disk stays a clean 404.
        self.assertEqual(
            self.staff.get(f"/api/admin/feedback/{fb.pk}/audio").status_code, 404
        )

    def test_admin_list_filters_and_row_shape(self):
        self.row()
        resolved = self.row(
            reasons=["correct_marked_wrong"],
            status="resolved",
            resolved_by=self.admin,
            resolved_at=timezone.now(),
        )
        duel = Duel.objects.create(
            a=self.a, b=self.admin, scope=[1], size=1, mode="invite"
        )
        turn = Round.objects.create(duel=duel, number=1, target=ensure_default_target(self.card.target.item))
        self.row(
            scene="duel",
            card=None,
            round=turn,
            duel=duel,
            snapshot={"scene": "duel", "round": {"number": 1}},
        )
        r = self.get("admin/feedback")
        self.assertEqual(r.status_code, 200)
        data = r.json()
        self.assertEqual(data["total"], 3)
        self.assertEqual(data["page"], 1)
        self.assertEqual(data["page_size"], 25)
        self.assertEqual([e["id"] for e in data["feedback"]], sorted(
            [e["id"] for e in data["feedback"]], reverse=True))
        shape = data["feedback"][0]
        self.assertEqual(shape["user"]["name"], "Alice")
        # The documented interface keeps scene_ref while the view renders
        # localized labels from the numeric identifiers.
        self.assertIn("scene_ref", shape)
        self.assertIn("card_id", shape)
        self.assertIn("review_id", shape)
        self.assertIn("audio_url", shape)
        self.assertIn("snapshot", shape)
        self.assertIsNone(shape["audio_url"])
        # Scene filter; rows carry numeric identifiers for localized labels.
        data = self.get("admin/feedback?scene=duel").json()
        self.assertEqual([e["scene"] for e in data["feedback"]], ["duel"])
        self.assertEqual(data["feedback"][0]["duel_id"], duel.pk)
        self.assertEqual(data["feedback"][0]["round_number"], 1)
        self.assertIsNone(data["feedback"][0]["card_id"])
        self.assertEqual(
            data["feedback"][0]["scene_ref"], f"duel {duel.pk} · round 1"
        )
        study = self.get("admin/feedback?scene=study").json()["feedback"]
        self.assertEqual(study[0]["card_id"], self.card.pk)
        self.assertIsNone(study[0]["duel_id"])
        self.assertEqual(study[0]["scene_ref"], f"card {self.card.pk}")
        # Category filter (exact CSV column, SQLite-safe).
        self.assertEqual(self.get("admin/feedback?category=grading").json()["total"], 1)
        self.assertEqual(self.get("admin/feedback?category=question").json()["total"], 2)
        # Reason filter.
        data = self.get("admin/feedback?reason=correct_marked_wrong").json()
        self.assertEqual([e["id"] for e in data["feedback"]], [resolved.pk])
        # Status filter and combinations.
        self.assertEqual(self.get("admin/feedback?status=resolved").json()["total"], 1)
        self.assertEqual(
            self.get("admin/feedback?scene=duel&reason=correct_marked_wrong").json()["total"], 0
        )
        self.assertEqual(
            self.get("admin/feedback?scene=study&category=grading").json()["total"], 1
        )
        self.assertEqual(
            self.get("admin/feedback?scene=duel&category=question").json()["total"], 1
        )
        # Invalid filter values are ignored, not errors, matching library().
        self.assertEqual(self.get("admin/feedback?scene=nope").json()["total"], 3)

    def test_admin_list_pagination_boundaries(self):
        for _ in range(26):
            self.row()
        first = self.get("admin/feedback?page=1").json()
        second = self.get("admin/feedback?page=2").json()
        self.assertEqual(first["total"], 26)
        self.assertEqual(len(first["feedback"]), 25)
        self.assertEqual(len(second["feedback"]), 1)
        self.assertEqual(
            [e["id"] for e in first["feedback"] + second["feedback"]],
            list(reversed([fb.pk for fb in Feedback.objects.order_by("id")])),
        )
        self.assertEqual(self.get("admin/feedback?page=3").json()["feedback"], [])

    def test_admin_status_toggle_updates_resolved_fields(self):
        fb = self.row()
        r = post(self.staff, f"admin/feedback/{fb.pk}/status", {"status": "resolved"})
        self.assertEqual(r.status_code, 200)
        body = r.json()
        self.assertEqual(body["status"], "resolved")
        self.assertEqual(body["resolved_by"], "Admin")
        self.assertIsNotNone(body["resolved_at"])
        fb.refresh_from_db()
        self.assertEqual(fb.status, "resolved")
        self.assertEqual(fb.resolved_by, self.admin)
        self.assertIsNotNone(fb.resolved_at)
        # Back to open clears both fields.
        r = post(self.staff, f"admin/feedback/{fb.pk}/status", {"status": "open"})
        self.assertEqual(r.json()["resolved_by"], None)
        fb.refresh_from_db()
        self.assertEqual(fb.status, "open")
        self.assertIsNone(fb.resolved_by)
        self.assertIsNone(fb.resolved_at)
        # Invalid status and unknown ids are rejected.
        self.assertEqual(
            post(self.staff, f"admin/feedback/{fb.pk}/status", {"status": "closed"}).status_code,
            400,
        )
        self.assertEqual(
            post(self.staff, "admin/feedback/99999/status", {"status": "resolved"}).status_code,
            404,
        )

    def test_admin_audio_streams_exact_wav_with_private_cache(self):
        with tempfile.TemporaryDirectory() as tmp, override_settings(DATA=Path(tmp)):
            buf = io.BytesIO()
            with wave.open(buf, "wb") as f:
                f.setparams((1, 2, 16000, 0, "NONE", ""))
                f.writeframes(bytes(3200))
            audio = buf.getvalue()
            folder = Path(tmp) / "feedback_audio"
            folder.mkdir()
            (folder / "a.wav").write_bytes(audio)
            (Path(tmp) / "escape.wav").write_bytes(b"secret outside feedback_audio")
            kept = self.row(
                reasons=["correct_marked_wrong"],
                audio_path="a.wav",
                audio_available=True,
            )
            missing = self.row(audio_path="ghost.wav", audio_available=True)
            traversal = self.row(audio_path="../escape.wav", audio_available=True)
            disabled = self.row(audio_available=False)

            r = self.staff.get(f"/api/admin/feedback/{kept.pk}/audio")
            self.assertEqual(r.status_code, 200)
            self.assertEqual(r.headers["Content-Type"], "audio/wav")
            self.assertEqual(r.headers["Cache-Control"], "private, no-store")
            self.assertEqual(b"".join(r.streaming_content), audio)
            for fb in (missing, traversal, disabled):
                r = self.staff.get(f"/api/admin/feedback/{fb.pk}/audio")
                self.assertEqual(r.status_code, 404)
                # No response may leak the file stored outside the folder.
                self.assertNotIn(b"secret outside", r.content)


class ExportFeedbackTests(TestCase):
    """CLI export: UTF-8 JSONL bundle, shared filters, missing-audio resilience."""

    def setUp(self):
        self.a, self.b = [
            User.objects.create_user(n, first_name=n) for n in ("Alice", "Bea")
        ]
        collection = Collection.objects.create(name="科学常识", tags=[])
        item = Item.objects.create(
            collection=collection,
            kind="knowledge",
            text="光合作用把光能转化为化学能。",
        )
        self.card = Card.objects.create(target=ensure_default_target(item), content=CONTENT)
        self.snapshot = {
            "scene": "study",
            "item": {"text": "光合作用把光能转化为化学能。"},
            "content": CONTENT,
        }

    def fb(self, **kw):
        reasons = kw.pop("reasons", ["trivial_point"])
        categories = kw.pop("categories", sorted({REASON_CATEGORY[r] for r in reasons}))
        return Feedback.objects.create(
            user=kw.pop("user", self.a),
            item=kw.pop("item", self.card.target.item),
            scene=kw.pop("scene", "study"),
            card=kw.pop("card", self.card),
            reasons=reasons,
            categories=categories,
            categories_csv="," + ",".join(categories) + ",",
            reasons_csv="," + ",".join(reasons) + ",",
            snapshot=kw.pop("snapshot", self.snapshot),
            **kw,
        )

    def test_full_export_writes_utf8_jsonl_snapshot_and_matching_audio(self):
        with tempfile.TemporaryDirectory() as tmp, override_settings(DATA=Path(tmp)):
            audio = wav_file().read()
            folder = Path(tmp) / "feedback_audio"
            folder.mkdir()
            (folder / "keep.wav").write_bytes(audio)
            kept = self.fb(
                reasons=["correct_marked_wrong", "trivial_point"],
                audio_path="keep.wav",
                audio_available=True,
                audio_sha256=hashlib.sha256(audio).hexdigest(),
            )
            plain = self.fb(user=self.b)
            out = Path(tmp) / "bundle"
            stdout = io.StringIO()
            call_command("export_feedback", "--output", str(out), stdout=stdout)

            raw = (out / "feedback.jsonl").read_bytes()
            # ensure_ascii=False keeps the frozen Chinese prompt human-readable.
            self.assertIn("光合作用".encode("utf-8"), raw)
            rows = [json.loads(line) for line in raw.decode("utf-8").splitlines()]
            self.assertEqual([r["id"] for r in rows], [kept.pk, plain.pk])
            self.assertEqual(rows[0]["snapshot"], self.snapshot)
            self.assertEqual(rows[0]["user_name"], "Alice")
            self.assertEqual(rows[0]["scene"], "study")
            self.assertEqual(rows[0]["reasons"], ["correct_marked_wrong", "trivial_point"])
            self.assertEqual(rows[0]["audio_file"], f"audio/feedback-{kept.pk}-keep.wav")
            self.assertEqual(rows[0]["audio_sha256"], kept.audio_sha256)
            self.assertEqual((out / rows[0]["audio_file"]).read_bytes(), audio)
            self.assertIsNone(rows[1]["audio_file"])
            self.assertNotIn("audio_missing_on_disk", rows[1])
            text = stdout.getvalue()
            self.assertIn("Exported 2 feedback record(s)", text)
            self.assertIn("Audio files copied: 1", text)
            self.assertIn("correct_marked_wrong: 1", text)
            self.assertIn("trivial_point: 2", text)

    def test_combined_filters_and_no_audio_skip_audio_copy(self):
        with tempfile.TemporaryDirectory() as tmp, override_settings(DATA=Path(tmp)):
            audio = wav_file().read()
            folder = Path(tmp) / "feedback_audio"
            folder.mkdir()
            (folder / "duel.wav").write_bytes(audio)
            self.fb(
                scene="study",
                reasons=["too_many_blanks"],
                created_at=timezone.now() - timedelta(days=3),
            )
            self.fb(scene="duel", reasons=["correct_marked_wrong"])  # open: filtered out
            match = self.fb(
                scene="duel",
                reasons=["correct_marked_wrong"],
                status="resolved",
                resolved_at=timezone.now(),
                audio_path="duel.wav",
                audio_available=True,
            )
            out = Path(tmp) / "bundle"
            stdout = io.StringIO()
            call_command(
                "export_feedback",
                "--output",
                str(out),
                "--scene",
                "duel",
                "--category",
                "grading",
                "--reason",
                "correct_marked_wrong",
                "--status",
                "resolved",
                "--since",
                timezone.localdate().isoformat(),
                "--no-audio",
                stdout=stdout,
            )

            rows = [
                json.loads(line)
                for line in (out / "feedback.jsonl").read_text(encoding="utf-8").splitlines()
            ]
            self.assertEqual([r["id"] for r in rows], [match.pk])
            self.assertEqual(rows[0]["status"], "resolved")
            self.assertTrue(rows[0]["resolved_at"])
            self.assertIsNone(rows[0]["audio_file"])
            # --no-audio must not copy recordings nor create the audio/ folder.
            self.assertFalse((out / "audio").exists())
            self.assertIn("Audio files copied: 0", stdout.getvalue())

    def test_invalid_since_and_unknown_reason_raise_command_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = str(Path(tmp) / "bundle")
            for since in ("2026/01/01", "2026-1-5", ""):
                with self.assertRaises(CommandError):
                    call_command("export_feedback", "--output", out, "--since", since)
            with self.assertRaises(CommandError):
                call_command("export_feedback", "--output", out, "--reason", "too_vague")
            # Validation happens before the output directory is touched.
            self.assertFalse(Path(out).exists())

    def test_since_filters_by_inclusive_local_midnight(self):
        with tempfile.TemporaryDirectory() as tmp, override_settings(DATA=Path(tmp)):
            midnight = timezone.make_aware(
                datetime.combine(timezone.localdate(), datetime.min.time()),
                timezone.get_current_timezone(),
            )
            # Identical rows may only differ by creation time: the second is
            # exactly at local midnight, the first one second before it.
            before = self.fb(created_at=midnight - timedelta(seconds=1))
            at = self.fb(created_at=midnight)
            out = Path(tmp) / "bundle"
            call_command(
                "export_feedback",
                "--output",
                str(out),
                "--since",
                timezone.localdate().isoformat(),
                stdout=io.StringIO(),
            )
            rows = [
                json.loads(line)
                for line in (out / "feedback.jsonl").read_text(encoding="utf-8").splitlines()
            ]
            self.assertEqual([r["id"] for r in rows], [at.pk])
            self.assertNotIn(before.pk, {r["id"] for r in rows})

    def test_private_fresh_output_and_reuse_rejection(self):
        with tempfile.TemporaryDirectory() as tmp, override_settings(DATA=Path(tmp)):
            audio = wav_file().read()
            folder = Path(tmp) / "feedback_audio"
            folder.mkdir()
            (folder / "keep.wav").write_bytes(audio)
            kept = self.fb(
                reasons=["correct_marked_wrong"],
                audio_path="keep.wav",
                audio_available=True,
                audio_sha256=hashlib.sha256(audio).hexdigest(),
            )
            out = Path(tmp) / "bundle"
            old_umask = os.umask(0o022)
            try:
                call_command("export_feedback", "--output", str(out), stdout=io.StringIO())
                # Student data must stay owner-only under a normal umask.
                self.assertEqual(out.stat().st_mode & 0o777, 0o700)
                self.assertEqual((out / "feedback.jsonl").stat().st_mode & 0o777, 0o600)
                self.assertEqual((out / "audio").stat().st_mode & 0o777, 0o700)
                wav = out / "audio" / f"feedback-{kept.pk}-keep.wav"
                self.assertEqual(wav.stat().st_mode & 0o777, 0o600)
                first_wav = wav.read_bytes()
                first_jsonl = (out / "feedback.jsonl").read_bytes()

                # A reused target is refused without touching the first bundle.
                with self.assertRaises(CommandError):
                    call_command(
                        "export_feedback", "--output", str(out), stdout=io.StringIO()
                    )
                self.assertEqual(wav.read_bytes(), first_wav)
                self.assertEqual((out / "feedback.jsonl").read_bytes(), first_jsonl)
                self.assertEqual(
                    sorted(p.name for p in out.iterdir()), ["audio", "feedback.jsonl"]
                )

                # A private, empty directory is accepted.
                empty = Path(tmp) / "empty"
                empty.mkdir(mode=0o700)
                call_command(
                    "export_feedback", "--output", str(empty), stdout=io.StringIO()
                )
                self.assertTrue((empty / "feedback.jsonl").is_file())
            finally:
                os.umask(old_umask)

    def test_concurrent_claim_refused_before_audio_copy(self):
        with tempfile.TemporaryDirectory() as tmp, override_settings(DATA=Path(tmp)):
            audio = wav_file().read()
            folder = Path(tmp) / "feedback_audio"
            folder.mkdir()
            (folder / "keep.wav").write_bytes(audio)
            self.fb(
                audio_path="keep.wav",
                audio_available=True,
                audio_sha256=hashlib.sha256(audio).hexdigest(),
            )
            out = Path(tmp) / "bundle"
            out.mkdir(mode=0o700)
            real_open = os.open

            def raced_open(path, flags, *args, **kwargs):
                # Another export claims the manifest in the window between
                # the freshness check and this exclusive open.
                if flags & os.O_EXCL:
                    real_open(path, os.O_WRONLY | os.O_CREAT, 0o600)
                return real_open(path, flags, *args, **kwargs)

            with patch("os.open", side_effect=raced_open):
                with self.assertRaises(CommandError):
                    call_command(
                        "export_feedback", "--output", str(out), stdout=io.StringIO()
                    )
            # The other export's claim is untouched and no audio was copied.
            self.assertEqual(sorted(p.name for p in out.iterdir()), ["feedback.jsonl"])
            self.assertEqual((out / "feedback.jsonl").stat().st_size, 0)
            self.assertFalse((out / "audio").exists())

    def test_missing_or_traversal_audio_warns_and_export_continues(self):
        with tempfile.TemporaryDirectory() as tmp, override_settings(DATA=Path(tmp)):
            audio = wav_file().read()
            folder = Path(tmp) / "feedback_audio"
            folder.mkdir()
            (folder / "present.wav").write_bytes(audio)
            (Path(tmp) / "escape.wav").write_bytes(b"secret outside feedback_audio")
            gone = self.fb(audio_path="ghost.wav", audio_available=True)
            traversal = self.fb(audio_path="../escape.wav", audio_available=True)
            kept = self.fb(audio_path="present.wav", audio_available=True)
            disabled = self.fb(audio_available=False)
            out = Path(tmp) / "bundle"
            stdout, stderr = io.StringIO(), io.StringIO()
            call_command(
                "export_feedback", "--output", str(out), stdout=stdout, stderr=stderr
            )

            rows = {}
            for line in (out / "feedback.jsonl").read_text(encoding="utf-8").splitlines():
                row = json.loads(line)
                rows[row["id"]] = row
            self.assertEqual(len(rows), 4)
            for fb in (gone, traversal):
                self.assertTrue(rows[fb.pk]["audio_missing_on_disk"])
                self.assertIsNone(rows[fb.pk]["audio_file"])
            self.assertEqual(
                rows[kept.pk]["audio_file"], f"audio/feedback-{kept.pk}-present.wav"
            )
            # No export may leak a recording stored outside feedback_audio.
            for path in (out / "audio").glob("*.wav"):
                self.assertNotIn(b"secret outside", path.read_bytes())
            self.assertIsNone(rows[disabled.pk]["audio_file"])
            self.assertNotIn("audio_missing_on_disk", rows[disabled.pk])
            self.assertEqual(stderr.getvalue().count("Warning"), 2)
            self.assertIn("Audio files copied: 1", stdout.getvalue())
            self.assertIn("missing on disk", stdout.getvalue())


class TargetSchemaTests(TestCase):
    def setUp(self):
        self.collection = Collection.objects.create(name="Classical")
        self.other_collection = Collection.objects.create(name="Science")
        self.a = User.objects.create_user("alice", password="test-password", first_name="Alice")
        self.b = User.objects.create_user("bob", password="test-password", first_name="Bob")

    def test_item_uniqueness_allows_same_text_across_kinds_and_guards_source_id(self):
        poem = Item.objects.create(
            collection=self.collection,
            kind="passage",
            title="示儿",
            text="死去元知万事空，\n但悲不见九州同。",
        )
        classical = Item.objects.create(
            collection=self.collection,
            kind="classical",
            source_id="IMG_8324_01",
            title="示儿",
            text=poem.text,
            payload={"genre": "古诗词"},
        )
        self.assertEqual(poem.text, classical.text)
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                Item.objects.create(
                    collection=self.collection,
                    kind="passage",
                    text=poem.text,
                )

        # Multiple empty source_id values are allowed in the same (collection, kind).
        Item.objects.create(
            collection=self.collection, kind="knowledge", source_id="", text="Fact A"
        )
        Item.objects.create(
            collection=self.collection, kind="knowledge", source_id="", text="Fact B"
        )
        # Same non-empty source_id is allowed across collections or kinds.
        Item.objects.create(
            collection=self.other_collection,
            kind="classical",
            source_id="IMG_8324_01",
            text="Other copy",
        )
        Item.objects.create(
            collection=self.collection,
            kind="passage",
            source_id="IMG_8324_01",
            text="Passage with same source_id",
        )
        # Duplicate non-empty (collection, kind, source_id) is rejected.
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                Item.objects.create(
                    collection=self.collection,
                    kind="classical",
                    source_id="IMG_8324_01",
                    text="Different text same source_id",
                )

    def test_multiple_targets_per_item_and_constraints(self):
        item = Item.objects.create(
            collection=self.collection,
            kind="classical",
            source_id="IMG_8324_01",
            title="示儿",
            text="死去元知万事空，\n但悲不见九州同。",
        )
        t1 = Target.objects.create(
            item=item, key="gloss:u1:但", dimension="gloss", question_format="cloze"
        )
        t2 = Target.objects.create(
            item=item, key="theme", dimension="theme", question_format="open_qa", order=1
        )
        # Duplicate (item, key) is rejected.
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                Target.objects.create(item=item, key="gloss:u1:但")

        # Each target under the same item holds its own active Card, Progress, and duel Round.
        c1 = Card.objects.create(target=t1, content=CONTENT, active=True)
        c2 = Card.objects.create(target=t2, content=CONTENT, active=True)
        Card.objects.create(target=t1, content=CONTENT, active=False)
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                Card.objects.create(target=t1, content=CONTENT, active=True)

        now = timezone.now()
        Progress.objects.create(user=self.a, target=t1, memory={"s": 1}, due=now)
        Progress.objects.create(user=self.a, target=t2, memory={"s": 2}, due=now)
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                Progress.objects.create(user=self.a, target=t1, memory={}, due=now)

        duel = Duel.objects.create(
            a=self.a,
            b=self.b,
            scope=[self.collection.pk],
            item_scope=[item.pk],
            size=2,
            mode="invite",
            state="ready",
        )
        r1 = Round.objects.create(duel=duel, number=1, target=t1, card=c1, content=CONTENT)
        r2 = Round.objects.create(duel=duel, number=2, target=t2, card=c2, content=CONTENT)
        self.assertEqual((r1.card_id, r2.card_id), (c1.pk, c2.pk))
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                Round.objects.create(duel=duel, number=3, target=t1, content=CONTENT)

    def test_open_qa_quick_seconds_setting_and_pyyaml_available(self):
        import yaml

        self.assertEqual(yaml.safe_load("a: 1"), {"a": 1})
        base_env = {k: v for k, v in os.environ.items() if k != "OPEN_QA_QUICK_SECONDS"}
        default_out = subprocess.check_output(
            [
                sys.executable,
                "-c",
                "import arena.settings as s; print(s.OPEN_QA_QUICK_SECONDS)",
            ],
            env=base_env,
            text=True,
        ).strip()
        self.assertEqual(float(default_out), 15.0)
        override_out = subprocess.check_output(
            [
                sys.executable,
                "-c",
                "import arena.settings as s; print(s.OPEN_QA_QUICK_SECONDS)",
            ],
            env={**base_env, "OPEN_QA_QUICK_SECONDS": "22.5"},
            text=True,
        ).strip()
        self.assertEqual(float(override_out), 22.5)

    def test_import_allows_same_text_across_kinds_and_archive_preserves_staff_card_preview(
        self,
    ):
        staff = User.objects.create_user(
            "staff_schema", password="test-password", is_staff=True
        )
        staff_client = Client()
        staff_client.force_login(staff)
        learner_client = Client()
        learner_client.force_login(self.a)

        r = post(
            staff_client,
            "admin/import",
            {
                "collection": self.collection.pk,
                "items": [
                    {"type": "knowledge", "text": "Shared line"},
                    {"type": "passage", "text": "Shared line"},
                    {"type": "knowledge", "text": "Shared line"},
                ],
            },
        )
        self.assertEqual(r.status_code, 200)
        self.assertEqual(
            r.json(),
            {
                "added": 2,
                "updated": 0,
                "skipped": 1,
                "targets_added": 1,
                "targets_updated": 0,
                "targets_archived": 0,
            },
        )
        item = Item.objects.get(
            collection=self.collection, kind="knowledge", text="Shared line"
        )
        self.assertTrue(Job.objects.filter(kind="decompose", item=item).exists())
        target = ensure_default_target(item)
        self.assertEqual((target.key, target.dimension), ("legacy:default", "core"))
        # ensure_default_target resolves legacy:default by name even if another target has order=0.
        Target.objects.create(item=item, key="alt:first", order=0)
        self.assertEqual(ensure_default_target(item).pk, target.pk)

        Card.objects.create(target=target, content=CONTENT, active=True)
        self.assertEqual(
            post(staff_client, "admin/item", {"id": item.pk, "action": "archive"}).status_code,
            200,
        )
        target.refresh_from_db()
        self.assertTrue(target.archived)
        # Staff manage view keeps stored active card preview with ready=False.
        managed = staff_client.get(
            f"/api/library?manage=1&collection={self.collection.pk}"
        ).json()["items"]
        archived_row = next(row for row in managed if row["id"] == item.pk)
        self.assertTrue(archived_row["archived"])
        self.assertFalse(archived_row["ready"])
        self.assertEqual(archived_row["card"], CONTENT)
        # Learners do not see archived items and readiness count excludes them
        # (only the synchronously created passage target is ready).
        learner_items = learner_client.get(
            f"/api/library?collection={self.collection.pk}"
        ).json()["items"]
        self.assertNotIn(item.pk, [row["id"] for row in learner_items])
        home_cols = {
            c["id"]: c for c in learner_client.get("/api/home").json()["collections"]
        }
        self.assertEqual(home_cols[self.collection.pk]["ready"], 1)

        self.assertEqual(
            post(staff_client, "admin/item", {"id": item.pk, "action": "restore"}).status_code,
            200,
        )
        target.refresh_from_db()
        self.assertFalse(target.archived)

    def test_export_sqlite_items_reads_target_schema(self):
        from scripts import eval_card_prompts

        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "target_schema.sqlite3"
            conn = sqlite3.connect(db_path)
            conn.executescript(
                """
                CREATE TABLE arena_collection (id INTEGER PRIMARY KEY, name TEXT);
                CREATE TABLE arena_item (
                    id INTEGER PRIMARY KEY, collection_id INTEGER, kind TEXT,
                    title TEXT, text TEXT, archived INTEGER
                );
                CREATE TABLE arena_target (
                    id INTEGER PRIMARY KEY, item_id INTEGER, "order" INTEGER, archived INTEGER
                );
                CREATE TABLE arena_card (
                    id INTEGER PRIMARY KEY, target_id INTEGER, active INTEGER, content TEXT
                );
                INSERT INTO arena_collection VALUES (1, 'Geo');
                -- Item 1: unready target (order 0) + ready target (order 1) -> 1 row with ready card.
                INSERT INTO arena_item VALUES (1, 1, 'knowledge', 'Mixed', 'Canberra', 0);
                INSERT INTO arena_target VALUES (10, 1, 0, 0);
                INSERT INTO arena_target VALUES (11, 1, 1, 0);
                INSERT INTO arena_card VALUES (101, 11, 1, '{"prompt":"___","answers":["Canberra"],"explanation":"ok"}');
                -- Item 2: two ready targets -> 1 row with first ordered target's active card.
                INSERT INTO arena_item VALUES (2, 1, 'knowledge', 'Dual', 'Water', 0);
                INSERT INTO arena_target VALUES (20, 2, 0, 0);
                INSERT INTO arena_target VALUES (21, 2, 1, 0);
                INSERT INTO arena_card VALUES (200, 20, 1, '{"prompt":"First ___","answers":["H2O"],"explanation":"first"}');
                INSERT INTO arena_card VALUES (201, 21, 1, '{"prompt":"Second ___","answers":["O2"],"explanation":"second"}');
                -- Item 3: archived ready target + unarchived unready target -> 1 row with None.
                INSERT INTO arena_item VALUES (3, 1, 'knowledge', 'Unready', 'Mars', 0);
                INSERT INTO arena_target VALUES (30, 3, 0, 1);
                INSERT INTO arena_target VALUES (31, 3, 1, 0);
                INSERT INTO arena_card VALUES (300, 30, 1, '{"prompt":"Archived","answers":["x"],"explanation":"x"}');
                """
            )
            conn.close()
            rows = eval_card_prompts.export_sqlite_items(db_path)
            self.assertEqual([r["id"] for r in rows], [1, 2, 3])
            self.assertEqual(rows[0]["baseline_card"]["answers"], ["Canberra"])
            self.assertEqual(rows[1]["baseline_card"]["answers"], ["H2O"])
            self.assertIsNone(rows[2]["baseline_card"])


class TargetMigrationTests(unittest.TestCase):
    def test_lossless_migration_from_0006_to_0009_preserves_all_records(self):
        alias = "migration_test"
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "legacy_0006.sqlite3"
            connections.databases[alias] = {
                **connections.databases["default"],
                "NAME": str(db_path),
            }
            try:
                conn = connections[alias]
                executor = MigrationExecutor(conn)
                executor.migrate(
                    [("auth", "0012_alter_user_first_name_max_length"), ("arena", "0006_duel_waiting")]
                )
                old_apps = executor.loader.project_state(
                    [("auth", "0012_alter_user_first_name_max_length"), ("arena", "0006_duel_waiting")]
                ).apps

                OldUser = old_apps.get_model("auth", "User")
                OldCollection = old_apps.get_model("arena", "Collection")
                OldItem = old_apps.get_model("arena", "Item")
                OldCard = old_apps.get_model("arena", "Card")
                OldProgress = old_apps.get_model("arena", "Progress")
                OldReview = old_apps.get_model("arena", "Review")
                OldDuel = old_apps.get_model("arena", "Duel")
                OldRound = old_apps.get_model("arena", "Round")
                OldSubmission = old_apps.get_model("arena", "Submission")
                OldFeedback = old_apps.get_model("arena", "Feedback")
                OldJob = old_apps.get_model("arena", "Job")

                alice = OldUser.objects.using(alias).create(
                    username="alice", first_name="Alice", password="!"
                )
                bob = OldUser.objects.using(alias).create(
                    username="bob", first_name="Bob", password="!"
                )
                col = OldCollection.objects.using(alias).create(
                    name="Mixed", tags=["v1"]
                )
                # Use sparse old Item IDs far from sequential Target IDs (1, 2, 3) so any
                # accidental rewrite of FSRS memory["card_id"] to target.id is caught.
                k_item = OldItem.objects.using(alias).create(
                    id=101,
                    collection=col,
                    kind="knowledge",
                    title="Water",
                    text="Water is H2O.",
                    archived=False,
                    revision=2,
                )
                p_item = OldItem.objects.using(alias).create(
                    id=205,
                    collection=col,
                    kind="passage",
                    title="Poem",
                    text="Line 1\nLine 2",
                    archived=False,
                    revision=1,
                )
                arch_item = OldItem.objects.using(alias).create(
                    id=309,
                    collection=col,
                    kind="knowledge",
                    title="Old",
                    text="Retired fact",
                    archived=True,
                    revision=3,
                )

                updated_content = {**CONTENT, "prompt": "Updated ___ and ___."}
                old_card = OldCard.objects.using(alias).create(
                    item=k_item, content=CONTENT, active=False
                )
                active_card = OldCard.objects.using(alias).create(
                    item=k_item, content=updated_content, active=True
                )
                passage_card = OldCard.objects.using(alias).create(
                    item=p_item, content=CONTENT, active=True
                )

                now = timezone.now()
                reviewed_mem, _ = Scheduler().review_card(
                    Memory(card_id=k_item.id), Rating.Good, review_datetime=now
                )
                fsrs_memory = reviewed_mem.to_dict()
                due_time = reviewed_mem.due
                OldProgress.objects.using(alias).create(
                    user=alice, item=k_item, memory=fsrs_memory, due=due_time
                )
                OldProgress.objects.using(alias).create(
                    user=alice,
                    item=p_item,
                    memory=Memory(card_id=p_item.id).to_dict(),
                    due=due_time,
                )
                review = OldReview.objects.using(alias).create(
                    user=alice,
                    card=active_card,
                    grade="D",
                    units=["complete", "complete"],
                    elapsed_ms=4200,
                )
                duel = OldDuel.objects.using(alias).create(
                    a=alice,
                    b=bob,
                    scope=[col.id],
                    size=1,
                    mode="invite",
                    state="finished",
                    winner=alice,
                )
                turn = OldRound.objects.using(alias).create(
                    duel=duel,
                    number=1,
                    item=k_item,
                    content=CONTENT,
                    winner=alice,
                    outcome="point",
                )
                sub = OldSubmission.objects.using(alias).create(
                    round=turn,
                    user=alice,
                    digest="a" * 64,
                    expires=due_time,
                    status="correct",
                    units=["complete", "complete"],
                )
                study_fb = OldFeedback.objects.using(alias).create(
                    user=alice,
                    item=k_item,
                    scene="study",
                    card=active_card,
                    review=review,
                    categories=["question"],
                    reasons=["trivial_point"],
                    categories_csv=",question,",
                    reasons_csv=",trivial_point,",
                    snapshot={"scene": "study", "card_id": active_card.id},
                )
                duel_fb = OldFeedback.objects.using(alias).create(
                    user=alice,
                    item=k_item,
                    scene="duel",
                    duel=duel,
                    round=turn,
                    submission=sub,
                    categories=["grading"],
                    reasons=["correct_marked_wrong"],
                    categories_csv=",grading,",
                    reasons_csv=",correct_marked_wrong,",
                    snapshot={"scene": "duel", "round_id": turn.id},
                )
                card_job = OldJob.objects.using(alias).create(
                    item=p_item, round=None, revision=1, state="queued"
                )
                duel_job = OldJob.objects.using(alias).create(
                    item=k_item, round=turn, revision=2, state="done"
                )
                # Live generating duel where Job.item (p_item) differs from Round.item (k_item):
                # migration must map duel Job.target from Round.item while keeping Job.item intact.
                live_duel = OldDuel.objects.using(alias).create(
                    a=alice,
                    b=bob,
                    scope=[col.id],
                    size=1,
                    mode="invite",
                    state="generating",
                )
                live_round = OldRound.objects.using(alias).create(
                    duel=live_duel, number=1, item=k_item
                )
                live_duel_job = OldJob.objects.using(alias).create(
                    item=p_item, round=live_round, revision=1, state="queued"
                )

                # Migrate forward to latest target schema.
                executor.loader.build_graph()
                executor.migrate([("arena", "0009_enforce_target_constraints")])
                new_apps = executor.loader.project_state(
                    [("arena", "0009_enforce_target_constraints")]
                ).apps

                NewTarget = new_apps.get_model("arena", "Target")
                NewCard = new_apps.get_model("arena", "Card")
                NewProgress = new_apps.get_model("arena", "Progress")
                NewReview = new_apps.get_model("arena", "Review")
                NewRound = new_apps.get_model("arena", "Round")
                NewSubmission = new_apps.get_model("arena", "Submission")
                NewFeedback = new_apps.get_model("arena", "Feedback")
                NewJob = new_apps.get_model("arena", "Job")
                NewDuel = new_apps.get_model("arena", "Duel")

                self.assertEqual(NewTarget.objects.using(alias).count(), 3)
                tk = NewTarget.objects.using(alias).get(item_id=k_item.id)
                tp = NewTarget.objects.using(alias).get(item_id=p_item.id)
                ta = NewTarget.objects.using(alias).get(item_id=arch_item.id)
                self.assertNotEqual(tk.id, k_item.id)
                self.assertEqual(
                    (tk.key, tk.dimension, tk.question_format, tk.archived, tk.revision),
                    ("legacy:default", "core", "cloze", False, 2),
                )
                self.assertEqual(
                    (tp.key, tp.dimension, tp.question_format, tp.archived, tp.revision),
                    ("legacy:default", "recitation", "cloze", False, 1),
                )
                self.assertEqual(
                    (ta.key, ta.dimension, ta.archived, ta.revision),
                    ("legacy:default", "core", True, 3),
                )

                # All cards (active and historical) preserved with original flags and content.
                self.assertEqual(NewCard.objects.using(alias).count(), 3)
                migrated_old_card = NewCard.objects.using(alias).get(pk=old_card.id)
                migrated_active_card = NewCard.objects.using(alias).get(pk=active_card.id)
                migrated_passage_card = NewCard.objects.using(alias).get(pk=passage_card.id)
                self.assertEqual(
                    (migrated_old_card.target_id, migrated_old_card.active, migrated_old_card.content),
                    (tk.id, False, CONTENT),
                )
                self.assertEqual(
                    (migrated_active_card.target_id, migrated_active_card.active, migrated_active_card.content),
                    (tk.id, True, updated_content),
                )
                self.assertEqual(
                    (migrated_passage_card.target_id, migrated_passage_card.active),
                    (tp.id, True),
                )

                # Real FSRS Progress memory (preserving original card_id=101) & due preserved verbatim.
                self.assertEqual(NewProgress.objects.using(alias).count(), 2)
                pk_row = NewProgress.objects.using(alias).get(
                    user_id=alice.id, target_id=tk.id
                )
                self.assertEqual(pk_row.memory, fsrs_memory)
                self.assertEqual(pk_row.memory["card_id"], 101)
                self.assertEqual(Memory.from_dict(pk_row.memory).to_dict(), fsrs_memory)
                self.assertEqual(pk_row.due, due_time)

                # Reload Review, Round, Submission, Feedback, Duel, and Jobs by original PK.
                migrated_review = NewReview.objects.using(alias).get(pk=review.id)
                self.assertEqual(
                    (migrated_review.user_id, migrated_review.card_id, migrated_review.grade, migrated_review.elapsed_ms),
                    (alice.id, active_card.id, "D", 4200),
                )
                new_round = NewRound.objects.using(alias).get(pk=turn.id)
                self.assertEqual(
                    (new_round.duel_id, new_round.target_id, new_round.card_id, new_round.outcome, new_round.winner_id),
                    (duel.id, tk.id, None, "point", alice.id),
                )
                migrated_sub = NewSubmission.objects.using(alias).get(pk=sub.id)
                self.assertEqual(
                    (migrated_sub.round_id, migrated_sub.user_id, migrated_sub.status, migrated_sub.digest),
                    (turn.id, alice.id, "correct", "a" * 64),
                )
                self.assertEqual(
                    NewDuel.objects.using(alias).get(pk=duel.id).item_scope, []
                )
                migrated_study_fb = NewFeedback.objects.using(alias).get(pk=study_fb.id)
                self.assertEqual(
                    (migrated_study_fb.item_id, migrated_study_fb.target_id, migrated_study_fb.card_id, migrated_study_fb.review_id),
                    (k_item.id, tk.id, active_card.id, review.id),
                )
                migrated_duel_fb = NewFeedback.objects.using(alias).get(pk=duel_fb.id)
                self.assertEqual(
                    (migrated_duel_fb.item_id, migrated_duel_fb.target_id, migrated_duel_fb.duel_id, migrated_duel_fb.round_id, migrated_duel_fb.submission_id),
                    (k_item.id, tk.id, duel.id, turn.id, sub.id),
                )
                new_card_job = NewJob.objects.using(alias).get(pk=card_job.id)
                self.assertEqual(
                    (new_card_job.kind, new_card_job.item_id, new_card_job.target_id, new_card_job.round_id, new_card_job.state),
                    ("card", p_item.id, tp.id, None, "queued"),
                )
                new_duel_job = NewJob.objects.using(alias).get(pk=duel_job.id)
                self.assertEqual(
                    (new_duel_job.kind, new_duel_job.item_id, new_duel_job.target_id, new_duel_job.round_id, new_duel_job.state),
                    ("duel", k_item.id, tk.id, turn.id, "done"),
                )
                # Mismatched live duel job maps target_id from live_round.item (tk), preserving both old FKs.
                migrated_live_round = NewRound.objects.using(alias).get(pk=live_round.id)
                self.assertEqual(migrated_live_round.target_id, tk.id)
                migrated_live_job = NewJob.objects.using(alias).get(pk=live_duel_job.id)
                self.assertEqual(
                    (
                        migrated_live_job.kind,
                        migrated_live_job.item_id,
                        migrated_live_job.round_id,
                        migrated_live_job.target_id,
                        migrated_live_job.state,
                    ),
                    ("duel", p_item.id, live_round.id, tk.id, "queued"),
                )

                # Post-migration constraints are actively enforced on the migrated SQLite DB.
                NewItem = new_apps.get_model("arena", "Item")
                NewItem.objects.using(alias).create(
                    collection_id=col.id,
                    kind="classical",
                    source_id="IMG_0001",
                    title="Poem",
                    text="Line 1\nLine 2",
                )
                with self.assertRaises(IntegrityError):
                    with transaction.atomic(using=alias):
                        NewCard.objects.using(alias).create(
                            target_id=tk.id, content=CONTENT, active=True
                        )
                with self.assertRaises(IntegrityError):
                    with transaction.atomic(using=alias):
                        NewProgress.objects.using(alias).create(
                            user_id=alice.id, target_id=tk.id, memory={}, due=due_time
                        )
                with self.assertRaises(IntegrityError):
                    with transaction.atomic(using=alias):
                        NewRound.objects.using(alias).create(
                            duel_id=duel.id, number=2, target_id=tk.id
                        )
            finally:
                connections[alias].close()
                del connections[alias]
                connections.databases.pop(alias, None)

    def test_migration_0009_to_0010_deletes_duel_jobs_and_preserves_other_jobs(self):
        alias = "mig0010_test"
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "mig0010.sqlite3"
            connections.databases[alias] = {
                **connections.databases["default"],
                "NAME": str(db_path),
            }
            try:
                connection = connections[alias]
                executor = MigrationExecutor(connection)
                executor.migrate([("arena", "0009_enforce_target_constraints")])
                apps_0009 = executor.loader.project_state(
                    [("arena", "0009_enforce_target_constraints")]
                ).apps
                UserModel = apps_0009.get_model("auth", "User")
                Col = apps_0009.get_model("arena", "Collection")
                It = apps_0009.get_model("arena", "Item")
                Tgt = apps_0009.get_model("arena", "Target")
                Dl = apps_0009.get_model("arena", "Duel")
                Rd = apps_0009.get_model("arena", "Round")
                Jb = apps_0009.get_model("arena", "Job")

                a = UserModel.objects.using(alias).create(username="ma")
                b = UserModel.objects.using(alias).create(username="mb")
                col = Col.objects.using(alias).create(name="Ancient")
                item = It.objects.using(alias).create(
                    collection=col, kind="knowledge", text="Q"
                )
                tgt = Tgt.objects.using(alias).create(
                    item=item, key="core:0", dimension="core", question_format="cloze"
                )
                duel = Dl.objects.using(alias).create(
                    a=a, b=b, scope=[col.id], size=1, mode="invite", state="generating"
                )
                turn = Rd.objects.using(alias).create(duel=duel, number=1, target=tgt)
                duel_job = Jb.objects.using(alias).create(
                    kind="duel", item=item, target=tgt, round=turn, revision=1, state="queued"
                )
                card_job = Jb.objects.using(alias).create(
                    kind="card", item=item, target=tgt, round=None, revision=1, state="queued"
                )
                dec_job = Jb.objects.using(alias).create(
                    kind="decompose", item=item, target=None, round=None, revision=1, state="queued"
                )

                executor.loader.build_graph()
                executor.migrate([("arena", "0010_remove_job_round")])
                apps_0010 = executor.loader.project_state(
                    [("arena", "0010_remove_job_round")]
                ).apps
                NewJob = apps_0010.get_model("arena", "Job")
                self.assertNotIn("round", [f.name for f in NewJob._meta.get_fields()])
                self.assertFalse(NewJob.objects.using(alias).filter(pk=duel_job.pk).exists())
                self.assertTrue(NewJob.objects.using(alias).filter(pk=card_job.pk).exists())
                self.assertTrue(NewJob.objects.using(alias).filter(pk=dec_job.pk).exists())
            finally:
                connections[alias].close()
                del connections[alias]
                connections.databases.pop(alias, None)


def _sample_classical_yaml(
    source_id="POEM_001",
    title="乞巧",
    *,
    gloss_meaning="碧蓝的天空。",
    extra_gloss=False,
    include_misconception=True,
):
    glosses = [
        {"term": "今宵", "category": "固定词组", "meaning": "今晚、今天夜里。"},
        {
            "term": "碧霄",
            "category": "固定词组",
            "pinyin": "bì xiāo",
            "meaning": gloss_meaning,
            "note": "注意“宵”和“霄”的区别。",
        },
    ]
    if extra_gloss:
        glosses.append(
            {"term": "河桥", "category": "固定词组", "meaning": "天河上的鹊桥。"}
        )
    comp = {
        "key_details": [
            {
                "focus": "前两句写了什么画面？",
                "insight": "写七夕夜晚人们仰望星空并联想牛郎织女鹊桥相会。",
                "evidence_unit_ids": [1],
            }
        ],
        "theme": {
            "core_message": "表达古人对美好生活与智慧巧手的向往。",
            "evidence_unit_ids": [1, 2],
        },
    }
    if include_misconception:
        comp["misconceptions"] = [
            {
                "myth": "认为这首诗主要是在抒发牛郎织女被迫分离的悲伤。",
                "correction": "全诗基调喜悦热闹、充满期盼，并非渲染离愁别绪。",
                "evidence_unit_ids": [2],
            }
        ]
    return {
        "schema_version": 1,
        "id": source_id,
        "category": "古诗词",
        "title": title,
        "attribution": {"author": "林杰", "period": "唐"},
        "source": {
            "text": "七夕今宵看碧霄，\n牵牛织女渡河桥。\n家家乞巧望秋月，\n穿尽红丝几万条。"
        },
        "translation": {
            "context_note": "农历七月初七是七夕节。",
            "full_translation": "七夕夜仰望碧蓝天空，家家对月穿针乞巧。",
            "units": [
                {
                    "id": 1,
                    "original": "七夕今宵看碧霄，\n牵牛织女渡河桥。",
                    "translation": "七夕的夜晚仰望碧蓝天空，仿佛看见牛郎织女渡过鹊桥。",
                    "notes": [
                        {
                            "type": "用典",
                            "explanation": "化用牛郎织女七夕鹊桥相会的传说。",
                        }
                    ],
                    "glosses": glosses,
                },
                {
                    "id": 2,
                    "original": "家家乞巧望秋月，\n穿尽红丝几万条。",
                    "translation": "家家户户望着秋月乞巧，穿过的红丝线多达几万条。",
                    "glosses": [
                        {"term": "乞巧", "category": "固定词组", "meaning": "向织女乞求灵巧。"}
                    ],
                },
            ],
        },
        "comprehension": comp,
    }


class SelectionImportWorkerCLITests(TestCase):
    def setUp(self):
        self.admin = User.objects.create_user("Admin35", first_name="Admin", is_staff=True)
        self.a = User.objects.create_user("Alice35", first_name="Alice")
        self.b = User.objects.create_user("Bea35", first_name="Bea")
        self.c = User.objects.create_user("Cara35", first_name="Cara")
        self.d = User.objects.create_user("Dan35", first_name="Dan")
        self.staff = Client()
        self.staff.force_login(self.admin)
        self.learner = Client()
        self.learner.force_login(self.a)
        self.col1 = Collection.objects.create(name="五年级古文", tags=["语文"])
        self.col2 = Collection.objects.create(name="自然科学", tags=["科学"])

    def _make_ready_targets(self, col, item_specs):
        """Create items with ready targets (active cards) for scheduler tests."""
        created_items = []
        for idx, (title, n_targets) in enumerate(item_specs, 1):
            item = Item.objects.create(
                collection=col,
                kind="classical",
                source_id=f"SYN_{col.pk}_{idx}",
                title=title,
                text=f"{title} 原文 {idx}",
            )
            targets = []
            for k in range(n_targets):
                t = Target.objects.create(
                    item=item,
                    key=f"gloss:u1:t{k}",
                    dimension="gloss",
                    question_format="cloze",
                    order=k,
                )
                Card.objects.create(
                    target=t,
                    content={
                        "format": "cloze",
                        "prompt": f"《{title}》词{k}的意思是___。",
                        "answers": [f"释义{k}"],
                        "explanation": "解析。",
                    },
                    active=True,
                )
                targets.append(t)
            created_items.append((item, targets))
        return created_items

    def test_resolve_scope_validation_and_ready_targets(self):
        items_c1 = self._make_ready_targets(self.col1, [("甲", 2), ("乙", 2)])
        items_c2 = self._make_ready_targets(self.col2, [("丙", 2)])
        archived_item = Item.objects.create(
            collection=self.col1, kind="knowledge", text="已归档", archived=True
        )
        # Add an unready target (no active card) and an archived target under active item.
        Target.objects.create(item=items_c1[0][0], key="unready:0", order=99)
        t_arch = Target.objects.create(
            item=items_c1[0][0], key="arch:0", archived=True, order=100
        )
        Card.objects.create(target=t_arch, content=CONTENT, active=True)

        sc_all = selection.resolve_scope({"collections": [self.col1.pk, self.col1.pk]})
        self.assertEqual(sc_all.collections, [self.col1.pk])
        self.assertEqual(sc_all.items, [])
        self.assertEqual(selection.ready_targets(sc_all).count(), 4)

        sc_item = selection.resolve_scope(
            {"collections": [self.col1.pk], "items": [items_c1[0][0].pk]}
        )
        self.assertEqual(sc_item.items, [items_c1[0][0].pk])
        self.assertEqual(selection.ready_targets(sc_item).count(), 2)

        for bad in (
            {},
            {"collections": []},
            {"collections": [999999]},
            {"collections": [self.col1.pk], "items": "not-a-list"},
            {"collections": [self.col1.pk], "items": [archived_item.pk]},
            {"collections": [self.col1.pk], "items": [items_c2[0][0].pk]},
            {"collections": [self.col1.pk], "items": [999999]},
        ):
            with self.assertRaises(common.Problem):
                selection.resolve_scope(bad)

    def test_sync_targets_fsrs_preservation_and_idempotent_classical_upsert(self):
        doc_v1 = _sample_classical_yaml()
        r1 = self.staff.post(
            f"/api/admin/import?collection={self.col1.pk}",
            data=yaml.safe_dump(doc_v1, allow_unicode=True).encode("utf-8"),
            content_type="application/yaml",
        )
        self.assertEqual(r1.status_code, 200)
        body1 = r1.json()
        self.assertEqual((body1["added"], body1["updated"], body1["skipped"]), (1, 0, 0))
        item = Item.objects.get(collection=self.col1, kind="classical", source_id="POEM_001")
        # 3 gloss + 2 unit_trans + 1 note + 1 key_detail + 1 theme + 1 misconception = 9 targets
        self.assertEqual(item.targets.count(), 9)
        self.assertEqual(Card.objects.filter(target__item=item, active=True).count(), 7)
        self.assertEqual(
            Job.objects.filter(item=item, kind="card", state="queued").count(), 2
        )

        # Record student FSRS Progress on 3 targets: unchanged gloss, modified gloss, removed misconception.
        t_unchanged = item.targets.get(key="gloss:u1:今宵")
        t_modified = item.targets.get(key="gloss:u1:碧霄")
        t_removed = item.targets.get(key="misconception:0")
        card_unchanged_before = Card.objects.get(target=t_unchanged, active=True)
        card_modified_before = Card.objects.get(target=t_modified, active=True)
        due = timezone.now() + timedelta(days=3)
        p1 = Progress.objects.create(user=self.a, target=t_unchanged, memory={"s": 1}, due=due)
        p2 = Progress.objects.create(user=self.a, target=t_modified, memory={"s": 2}, due=due)
        p3 = Progress.objects.create(user=self.a, target=t_removed, memory={"s": 3}, due=due)

        # Strict no-op re-import before worker runs: zero card/job/revision churn!
        rev_before = item.revision
        jobs_before = Job.objects.count()
        cards_before = Card.objects.count()
        r_noop = self.staff.post(
            f"/api/admin/import?collection={self.col1.pk}",
            data=yaml.safe_dump(doc_v1, allow_unicode=True).encode("utf-8"),
            content_type="application/yaml",
        )
        self.assertEqual(r_noop.status_code, 200)
        self.assertEqual(
            r_noop.json(),
            {
                "added": 0,
                "updated": 0,
                "skipped": 1,
                "targets_added": 0,
                "targets_updated": 0,
                "targets_archived": 0,
            },
        )
        item.refresh_from_db()
        self.assertEqual(item.revision, rev_before)
        self.assertEqual(Job.objects.count(), jobs_before)
        self.assertEqual(Card.objects.count(), cards_before)

        # Revised YAML: modify 碧霄 gloss, add 河桥 gloss, remove misconception.
        doc_v2 = _sample_classical_yaml(
            gloss_meaning="青蓝高远的天空。",
            extra_gloss=True,
            include_misconception=False,
        )
        r2 = self.staff.post(
            f"/api/admin/import?collection={self.col1.pk}",
            data=yaml.safe_dump(doc_v2, allow_unicode=True).encode("utf-8"),
            content_type="application/yaml",
        )
        self.assertEqual(r2.status_code, 200)
        body2 = r2.json()
        self.assertEqual((body2["added"], body2["updated"], body2["skipped"]), (0, 1, 0))
        self.assertEqual(body2["targets_added"], 1)
        self.assertGreaterEqual(body2["targets_updated"], 1)
        self.assertEqual(body2["targets_archived"], 1)

        # Unchanged target kept exact Card.pk and Progress.
        self.assertEqual(
            Card.objects.get(target=t_unchanged, active=True).pk,
            card_unchanged_before.pk,
        )
        self.assertEqual(Progress.objects.get(pk=p1.pk).memory, {"s": 1})

        # Modified gloss preserved Progress and replaced active Card (keeping old inactive card).
        t_modified.refresh_from_db()
        self.assertEqual(t_modified.revision, 2)
        card_modified_before.refresh_from_db()
        self.assertFalse(card_modified_before.active)
        card_modified_after = Card.objects.get(target=t_modified, active=True)
        self.assertNotEqual(card_modified_after.pk, card_modified_before.pk)
        self.assertEqual(card_modified_after.content["answers"], ["青蓝高远的天空"])
        self.assertEqual(Progress.objects.get(pk=p2.pk).memory, {"s": 2})

        # Added gloss exists and is immediately ready.
        t_added = item.targets.get(key="gloss:u1:河桥")
        self.assertFalse(t_added.archived)
        self.assertTrue(Card.objects.filter(target=t_added, active=True).exists())

        # Removed misconception is archived (not deleted), preserving Progress.
        t_removed.refresh_from_db()
        self.assertTrue(t_removed.archived)
        self.assertEqual(Progress.objects.get(pk=p3.pk).memory, {"s": 3})

        # Changing genre (古诗词 -> 文言文) with the same source_id refreshes unit_translation
        # cards so the prompt switches from "诗句" to "文言" while preserving FSRS Progress.
        t_ut = item.targets.get(key="unit_trans:u1")
        ut_card_before = Card.objects.get(target=t_ut, active=True)
        self.assertIn("诗句", ut_card_before.content["prompt"])
        p_ut = Progress.objects.create(
            user=self.a, target=t_ut, memory={"s": 4}, due=due
        )
        doc_v3 = {**doc_v2, "category": "文言文"}
        dry_status, dry_summary = catalog.upsert_classical_item(
            self.col1.pk, content.parse_item({**doc_v3, "type": "classical"}), dry_run=True
        )
        self.assertEqual(dry_status, "updated")
        self.assertGreaterEqual(dry_summary.cards_written, 1)
        r3 = self.staff.post(
            f"/api/admin/import?collection={self.col1.pk}",
            data=yaml.safe_dump(doc_v3, allow_unicode=True).encode("utf-8"),
            content_type="application/yaml",
        )
        self.assertEqual(r3.status_code, 200)
        self.assertEqual(r3.json()["updated"], 1)
        ut_card_before.refresh_from_db()
        self.assertFalse(ut_card_before.active)
        ut_card_after = Card.objects.get(target=t_ut, active=True)
        self.assertIn("文言", ut_card_after.content["prompt"])
        self.assertNotIn("诗句", ut_card_after.content["prompt"])
        self.assertEqual(Progress.objects.get(pk=p_ut.pk).memory, {"s": 4})

        # Changing only attribution or source.text with an already-active LLM-rendered target
        # (note:u1:0) must refresh that target with updated item context and preserve Progress.
        t_note = item.targets.get(key="note:u1:0")
        old_note_card = Card.objects.create(
            target=t_note,
            content={
                "format": "open_qa",
                "prompt": "旧版用典问题：请结合原句说明依据？",
                "reference": "化用牛郎织女传说。",
                "key_points": ["用典"],
                "explanation": "旧版解析。",
            },
            active=True,
        )
        p_note = Progress.objects.create(
            user=self.a, target=t_note, memory={"s": 5}, due=due
        )
        seen_contexts = []

        def fake_note_render(kind, item_ctx, target_spec, *, previous=None):
            seen_contexts.append(dict(item_ctx))
            period = item_ctx.get("attribution", {}).get("period", "")
            text_len = len(item_ctx.get("text", ""))
            return (
                {
                    "format": "open_qa",
                    "prompt": f"手法问题（{period}·{text_len}字）：请说明《乞巧》前两句运用了什么表达手法及判断依据？",
                    "reference": "化用牛郎织女七夕鹊桥相会的传说。",
                    "key_points": ["用典", "牛郎织女鹊桥相会"],
                    "explanation": "新版解析。",
                },
                {"card_model": "test-card", "dimension": "note"},
            )

        for variant_doc, expected_period, expected_text in (
            (
                {**doc_v3, "attribution": {"author": "林杰", "period": "晚唐"}},
                "晚唐",
                doc_v3["source"]["text"],
            ),
            (
                {
                    **doc_v3,
                    "attribution": {"author": "林杰", "period": "晚唐"},
                    "source": {
                        "text": doc_v3["source"]["text"] + "\n（修订校注版）"
                    },
                },
                "晚唐",
                doc_v3["source"]["text"] + "\n（修订校注版）",
            ),
        ):
            rev_before = t_note.revision
            seen_contexts.clear()
            dry_s, dry_sum = catalog.upsert_classical_item(
                self.col1.pk,
                content.parse_item({**variant_doc, "type": "classical"}),
                dry_run=True,
            )
            self.assertEqual(dry_s, "updated")
            self.assertGreaterEqual(dry_sum.jobs_queued, 1)

            resp = self.staff.post(
                f"/api/admin/import?collection={self.col1.pk}",
                data=yaml.safe_dump(variant_doc, allow_unicode=True).encode("utf-8"),
                content_type="application/yaml",
            )
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(resp.json()["updated"], 1)
            t_note.refresh_from_db()
            self.assertEqual(t_note.revision, rev_before + 1)
            self.assertTrue(
                Job.objects.filter(
                    item=item, target=t_note, kind="card", revision=t_note.revision
                ).exists()
            )
            with patch("arena.ai.render_target_card", side_effect=fake_note_render):
                while jobs.work_one():
                    pass
            self.assertEqual(
                Job.objects.get(
                    item=item, target=t_note, kind="card", revision=t_note.revision
                ).state,
                "done",
            )
            self.assertEqual(len(seen_contexts), 1)
            self.assertEqual(seen_contexts[0]["attribution"]["period"], expected_period)
            self.assertEqual(seen_contexts[0]["text"], expected_text)
            self.assertEqual(Progress.objects.get(pk=p_note.pk).memory, {"s": 5})

        old_note_card.refresh_from_db()
        self.assertFalse(old_note_card.active)
        self.assertIn(
            "晚唐", Card.objects.get(target=t_note, active=True).content["prompt"]
        )

    @patch.dict("os.environ", {"ARENA_IMPORT_TOKEN": "yaml-token"})
    def test_yaml_json_csv_import_api_and_web_uploads(self):
        c = Client(enforce_csrf_checks=True)
        auth = {"HTTP_AUTHORIZATION": "Bearer yaml-token"}

        # Single classical YAML via X-Collection header with application/x-yaml and text/yaml.
        doc = _sample_classical_yaml(source_id="API_YAML_1")
        r = c.post(
            "/api/v1/items/import",
            data=yaml.safe_dump(doc, allow_unicode=True).encode("utf-8"),
            content_type="application/x-yaml",
            HTTP_X_COLLECTION=str(self.col1.pk),
            **auth,
        )
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["added"], 1)

        # Batch YAML via text/yaml mixing knowledge + passage with attribution.
        batch_yaml = yaml.safe_dump(
            {
                "collection": self.col1.pk,
                "items": [
                    {"type": "knowledge", "title": "水", "text": "水由氢和氧组成。"},
                    {
                        "type": "passage",
                        "title": "静夜思",
                        "text": "床前明月光，\n疑是地上霜。",
                        "attribution": {"author": "李白", "period": "唐"},
                    },
                ],
            },
            allow_unicode=True,
        ).encode("utf-8")
        r_batch = c.post(
            "/api/v1/items/import",
            data=batch_yaml,
            content_type="text/yaml",
            **auth,
        )
        self.assertEqual(r_batch.status_code, 200)
        self.assertEqual(r_batch.json()["added"], 2)
        self.assertEqual(r_batch.json()["targets_added"], 3)  # 2 lines + 1 attribution
        passage = Item.objects.get(collection=self.col1, kind="passage", title="静夜思")
        self.assertEqual(
            passage.payload["attribution"], {"author": "李白", "period": "唐"}
        )
        self.assertEqual(
            list(passage.targets.order_by("order").values_list("key", flat=True)),
            ["line:1", "line:2", "attribution"],
        )
        self.assertEqual(Job.objects.filter(item=passage).count(), 0)

        # Malformed YAML, deeply nested YAML, non-mapping YAML, and oversized YAML return HTTP 400.
        r_bad_yaml = c.post(
            "/api/v1/items/import",
            data=b"collection: [unclosed",
            content_type="application/yaml",
            **auth,
        )
        self.assertEqual(r_bad_yaml.status_code, 400)
        self.assertIn("Invalid YAML", r_bad_yaml.json()["error"])

        deep_yaml = b"value: " + (b"[" * 500) + b"0" + (b"]" * 500)
        r_deep = c.post(
            "/api/v1/items/import",
            data=deep_yaml,
            content_type="application/yaml",
            **auth,
        )
        self.assertEqual(r_deep.status_code, 400)
        self.assertIn("Invalid YAML", r_deep.json()["error"])

        r_deep_file = self.staff.post(
            "/api/admin/import",
            {
                "collection": self.col1.pk,
                "file": SimpleUploadedFile("deep.yaml", deep_yaml),
            },
        )
        self.assertEqual(r_deep_file.status_code, 400)
        self.assertIn("Invalid YAML", r_deep_file.json()["error"])

        r_list_yaml = c.post(
            "/api/v1/items/import",
            data=b"- one\n- two\n",
            content_type="application/yaml",
            **auth,
        )
        self.assertEqual(r_list_yaml.status_code, 400)
        self.assertIn("YAML mapping", r_list_yaml.json()["error"])

        r_big = c.post(
            "/api/v1/items/import",
            data=b"a: " + (b"x" * (common.MAX_REQUEST_BODY_BYTES + 16)),
            content_type="application/yaml",
            **auth,
        )
        self.assertEqual(r_big.status_code, 400)

        # CSV upload with author, period, source columns for passage.
        csv_bytes = (
            "type,title,text,author,period,source\n"
            'passage,咏鹅,"鹅，鹅，鹅，\n曲项向天歌。",骆宾王,唐,全唐诗\n'
        ).encode("utf-8")
        r_csv = self.staff.post(
            "/api/admin/import",
            {
                "collection": self.col1.pk,
                "file": SimpleUploadedFile("passages.csv", csv_bytes),
            },
        )
        self.assertEqual(r_csv.status_code, 200)
        self.assertEqual(r_csv.json()["added"], 1)
        goose = Item.objects.get(title="咏鹅")
        self.assertEqual(
            goose.payload["attribution"],
            {"author": "骆宾王", "period": "唐", "source": "全唐诗"},
        )

        # .yaml and .json file uploads in import_web.
        doc_file = _sample_classical_yaml(source_id="FILE_YAML_1", title="乞巧二")
        doc_file["source"]["text"] = "七夕今宵看碧霄，\n牵牛织女渡河桥。（二）"
        r_yf = self.staff.post(
            "/api/admin/import",
            {
                "collection": self.col2.pk,
                "file": SimpleUploadedFile(
                    "poem.yaml",
                    yaml.safe_dump(doc_file, allow_unicode=True).encode("utf-8"),
                ),
            },
        )
        self.assertEqual(r_yf.status_code, 200)
        self.assertEqual(r_yf.json()["added"], 1)

        r_jf = self.staff.post(
            "/api/admin/import",
            {
                "collection": self.col2.pk,
                "file": SimpleUploadedFile(
                    "batch.json",
                    json.dumps(
                        {
                            "items": [
                                {"type": "knowledge", "title": "光速", "text": "真空中光速约30万公里每秒。"}
                            ]
                        }
                    ).encode("utf-8"),
                ),
            },
        )
        self.assertEqual(r_jf.status_code, 200)
        self.assertEqual(r_jf.json()["added"], 1)

        # Atomic batch rollback on invalid second row.
        count_before = Item.objects.count()
        r_fail = c.post(
            "/api/v1/items/import",
            data=json.dumps(
                {
                    "collection": self.col2.pk,
                    "items": [
                        {"type": "knowledge", "text": "应回滚的条目"},
                        {"type": "classical", "title": "缺少内容"},
                    ],
                }
            ),
            content_type="application/json",
            **auth,
        )
        self.assertEqual(r_fail.status_code, 400)
        self.assertIn("Row 2:", r_fail.json()["error"])
        self.assertEqual(Item.objects.count(), count_before)

    def test_select_study_cards_due_first_round_robin_and_item_scope(self):
        # 6 items x 5 targets each = 30 fresh ready targets.
        created = self._make_ready_targets(
            self.col1, [(f"古文{i}", 5) for i in range(1, 7)]
        )
        scope = selection.resolve_scope({"collections": [self.col1.pk]})

        # Fresh round-robin with count=6 must pick exactly 1 target from each of the 6 items.
        picked6 = selection.select_study_cards(
            self.a, scope, count=6, rng=random.Random(7)
        )
        self.assertEqual(len(picked6), 6)
        picked_items = set(
            Card.objects.filter(pk__in=picked6).values_list("target__item_id", flat=True)
        )
        self.assertEqual(len(picked_items), 6)

        # Due targets strictly precede fresh targets (ordered by due, target_id),
        # while future (not-yet-due) Progress targets are excluded.
        now = timezone.now()
        due_t1 = created[0][1][0]
        due_t2 = created[1][1][0]
        future_t = created[2][1][0]
        Progress.objects.create(
            user=self.a, target=due_t1, memory={}, due=now - timedelta(hours=2)
        )
        Progress.objects.create(
            user=self.a, target=due_t2, memory={}, due=now - timedelta(hours=1)
        )
        Progress.objects.create(
            user=self.a, target=future_t, memory={}, due=now + timedelta(days=5)
        )
        picked2 = selection.select_study_cards(
            self.a, scope, count=2, rng=random.Random(1)
        )
        expected_due_cards = set(
            Card.objects.filter(target__in=[due_t1, due_t2], active=True).values_list(
                "pk", flat=True
            )
        )
        self.assertEqual(set(picked2), expected_due_cards)

        # Future target never appears even when count >= total targets.
        all_picked = selection.select_study_cards(
            self.a, scope, count=50, rng=random.Random(3)
        )
        future_card_id = Card.objects.get(target=future_t, active=True).pk
        self.assertNotIn(future_card_id, all_picked)
        self.assertEqual(len(all_picked), 29)

        # Item-scoped narrowing returns cards strictly from the chosen item.
        narrow = selection.resolve_scope(
            {"collections": [self.col1.pk], "items": [created[0][0].pk]}
        )
        narrow_cards = selection.select_study_cards(
            self.a, narrow, count=10, rng=random.Random(9)
        )
        self.assertEqual(len(narrow_cards), 5)
        self.assertEqual(
            set(
                Card.objects.filter(pk__in=narrow_cards).values_list(
                    "target__item_id", flat=True
                )
            ),
            {created[0][0].pk},
        )

    def test_select_duel_targets_full_coverage_balance_single_item_and_isolation(self):
        # 2 classical texts totaling 25 targets (13 + 12).
        pair_items = self._make_ready_targets(
            self.col1, [("古诗甲", 13), ("古文乙", 12)]
        )
        item_a_id, item_b_id = pair_items[0][0].pk, pair_items[1][0].pk
        scope = selection.resolve_scope({"collections": [self.col1.pk]})
        rng = random.Random(42)

        seen_targets = []
        match_1_targets = set()
        base_time = timezone.now() - timedelta(hours=5)

        # Play 5 back-to-back 5-question duels -> all 25 targets covered before ANY repeat,
        # and each duel stays balanced (2–3 targets per text).
        for m in range(5):
            targets = selection.select_duel_targets(
                [self.a.pk, self.b.pk], scope, size=5, rng=rng
            )
            self.assertEqual(len(targets), 5)
            self.assertEqual(len({t.pk for t in targets}), 5)
            count_a = sum(1 for t in targets if t.item_id == item_a_id)
            count_b = sum(1 for t in targets if t.item_id == item_b_id)
            self.assertIn(count_a, (2, 3))
            self.assertIn(count_b, (2, 3))

            duel = Duel.objects.create(
                a=self.a,
                b=self.b,
                scope=scope.collections,
                size=5,
                mode="invite",
                state="finished",
                created=base_time + timedelta(minutes=m * 10),
            )
            for num, t in enumerate(targets, 1):
                Round.objects.create(duel=duel, number=num, target=t, outcome="a")
            if m == 0:
                match_1_targets = {t.pk for t in targets}
            seen_targets.extend(t.pk for t in targets)

        self.assertEqual(len(seen_targets), 25)
        self.assertEqual(len(set(seen_targets)), 25)

        # Match 6 must pick the oldest-played targets (from match 1) first!
        match_6 = selection.select_duel_targets(
            [self.a.pk, self.b.pk], scope, size=5, rng=rng
        )
        self.assertEqual({t.pk for t in match_6}, match_1_targets)

        # Unplayed rounds (outcome="") do NOT count as exposure.
        unplayed_duel = Duel.objects.create(
            a=self.c,
            b=self.d,
            scope=scope.collections,
            size=5,
            mode="invite",
            state="cancelled",
        )
        for num, t in enumerate(pair_items[0][1][:5], 1):
            Round.objects.create(duel=unplayed_duel, number=num, target=t, outcome="")
        # Fresh pair (C, D) is isolated from (A, B)'s exposure AND ignores unplayed rounds.
        cd_seen = set()
        for m in range(5):
            picks = selection.select_duel_targets(
                [self.c.pk, self.d.pk], scope, size=5, rng=random.Random(100 + m)
            )
            duel = Duel.objects.create(
                a=self.c,
                b=self.d,
                scope=scope.collections,
                size=5,
                mode="invite",
                state="finished",
                created=base_time + timedelta(minutes=m),
            )
            for num, t in enumerate(picks, 1):
                Round.objects.create(duel=duel, number=num, target=t, outcome="b")
            cd_seen.update(t.pk for t in picks)
        self.assertEqual(len(cd_seen), 25)

        # Single-text 10-question duel (1 item with 15 targets, size=10) succeeds with 10 distinct targets.
        single_items = self._make_ready_targets(self.col2, [("长篇古文", 15)])
        single_scope = selection.resolve_scope(
            {"collections": [self.col2.pk], "items": [single_items[0][0].pk]}
        )
        ten = selection.select_duel_targets(
            [self.a.pk, self.b.pk], single_scope, size=10, rng=random.Random(5)
        )
        self.assertEqual(len(ten), 10)
        self.assertEqual(len({t.pk for t in ten}), 10)
        self.assertEqual({t.item_id for t in ten}, {single_items[0][0].pk})

        # Uneven items (15 + 3 = 18 targets, size=5 across 4 matches) covers all 18 before repeating.
        col3 = Collection.objects.create(name="不均衡集合")
        uneven = self._make_ready_targets(col3, [("大篇", 15), ("小篇", 3)])
        uneven_scope = selection.resolve_scope({"collections": [col3.pk]})
        u_seen = set()
        for m in range(4):
            picks = selection.select_duel_targets(
                [self.a.pk, self.b.pk], uneven_scope, size=5, rng=random.Random(20 + m)
            )
            duel = Duel.objects.create(
                a=self.a,
                b=self.b,
                scope=uneven_scope.collections,
                size=5,
                mode="invite",
                state="finished",
                created=base_time + timedelta(minutes=m),
            )
            for num, t in enumerate(picks, 1):
                Round.objects.create(duel=duel, number=num, target=t, outcome="a")
            if m < 3:
                u_seen.update(t.pk for t in picks)
            else:
                # Match 4 starts with the 3 remaining unseen targets from 大篇, then balances with 小篇.
                u_seen.update(t.pk for t in picks)
                small_id = uneven[1][0].pk
                self.assertEqual(
                    sum(1 for t in picks if t.item_id == small_id), 2
                )
        self.assertEqual(len(u_seen), 18)

        # Insufficient ready targets raises Problem.
        with self.assertRaises(common.Problem):
            selection.select_duel_targets([self.a.pk, self.b.pk], single_scope, size=16)

    def test_worker_decompose_and_card_jobs_retry_obsolete_and_refresh(self):
        # 1) Knowledge decompose job: 1 item -> 2 atomic targets + active cards.
        r = post(
            self.staff,
            "admin/import",
            {
                "collection": self.col2.pk,
                "items": [
                    {
                        "type": "knowledge",
                        "title": "水的组成与沸点",
                        "text": "水由氢和氧组成。标准大气压下水的沸点是100℃。",
                    }
                ],
            },
        )
        self.assertEqual(r.status_code, 200)
        k_item = Item.objects.get(title="水的组成与沸点")
        job = Job.objects.get(item=k_item, kind="decompose")

        # Retry on transient failure -> queued -> fails after 3 attempts if persistent.
        with patch(
            "arena.ai.decompose_knowledge", side_effect=ai.ModelError("timeout")
        ):
            self.assertTrue(jobs.work_one())
        job.refresh_from_db()
        self.assertEqual((job.state, job.attempts), ("queued", 1))

        # Successful decompose creates 2 targets + 2 active cards.
        Job.objects.filter(pk=job.pk).update(available=timezone.now())
        decomposed = (
            [
                {
                    "key": "water_elements",
                    "core_focus": "水的组成元素",
                    "concept_type": "group",
                    "source_quote": "水由氢和氧组成",
                    "group_items": ["氢", "氧"],
                    "prompt": "水由___和___组成。",
                    "answers": ["氢", "氧"],
                    "explanation": "水由氢元素和氧元素组成。",
                },
                {
                    "key": "boiling_point",
                    "core_focus": "标准大气压下水的沸点",
                    "concept_type": "single",
                    "source_quote": "标准大气压下水的沸点是100℃",
                    "prompt": "标准大气压下水的沸点是___。",
                    "answers": ["100℃"],
                    "explanation": "标准大气压下水的沸点是100℃。",
                },
            ],
            {"card_model": "test-card"},
        )
        with patch("arena.ai.decompose_knowledge", return_value=decomposed):
            self.assertTrue(jobs.work_one())
        job.refresh_from_db()
        self.assertEqual(job.state, "done")
        self.assertEqual(k_item.targets.filter(archived=False).count(), 2)
        self.assertEqual(Card.objects.filter(target__item=k_item, active=True).count(), 2)

        # Obsolete revision guard on decompose job.
        stale_job = Job.objects.create(
            kind="decompose", item=k_item, target=None, revision=k_item.revision
        )
        k_item.revision += 1
        k_item.save(update_fields=["revision"])
        self.assertTrue(jobs.work_one())
        stale_job.refresh_from_db()
        self.assertEqual(stale_job.state, "obsolete")

        # 2) Classical note/misconception card jobs + single-target refresh via /api/admin/target.
        doc = _sample_classical_yaml(source_id="WORKER_POEM")
        self.staff.post(
            f"/api/admin/import?collection={self.col1.pk}",
            data=yaml.safe_dump(doc, allow_unicode=True).encode("utf-8"),
            content_type="application/yaml",
        )
        c_item = Item.objects.get(source_id="WORKER_POEM")
        note_target = c_item.targets.get(key="note:u1:0")
        mis_target = c_item.targets.get(key="misconception:0")

        def fake_render(kind, item_ctx, target_spec, *, previous=None):
            dim = target_spec["dimension"]
            if dim == "note":
                return (
                    {
                        "format": "open_qa",
                        "prompt": (
                            "《乞巧》前两句化用了什么典故？请说明判断依据。"
                            if previous is None
                            else "请结合《乞巧》前两句，说明诗中运用了什么典故及依据？"
                        ),
                        "reference": "化用牛郎织女七夕鹊桥相会的传说。",
                        "key_points": ["用典", "牛郎织女鹊桥相会"],
                        "explanation": "化用牛郎织女七夕鹊桥相会的传说。",
                    },
                    {"card_model": "test-card", "dimension": "note"},
                )
            return (
                {
                    "format": "open_qa",
                    "prompt": "《乞巧》中，有人认为这首诗主要是在抒发牛郎织女被迫分离的悲伤，你同意吗？为什么？",
                    "reference": "全诗基调喜悦热闹、充满期盼，并非渲染离愁别绪。",
                    "key_points": ["全诗基调喜悦热闹、充满期盼，并非渲染离愁别绪。"],
                    "explanation": "解析。",
                },
                {"card_model": "test-card", "dimension": "misconception"},
            )

        with patch("arena.ai.render_target_card", side_effect=fake_render):
            while jobs.work_one():
                pass

        note_card1 = Card.objects.get(target=note_target, active=True)
        self.assertEqual(note_card1.content["format"], "open_qa")
        self.assertTrue(Card.objects.filter(target=mis_target, active=True).exists())

        # Single-target refresh via POST /api/admin/target swaps active card and keeps history.
        r_ref = post(self.staff, "admin/target", {"id": note_target.pk, "action": "refresh"})
        self.assertEqual(r_ref.status_code, 200)
        with patch("arena.ai.render_target_card", side_effect=fake_render):
            self.assertTrue(jobs.work_one())
        note_card1.refresh_from_db()
        self.assertFalse(note_card1.active)
        self.assertEqual(Card.objects.filter(target=note_target).count(), 2)
        self.assertEqual(Card.objects.filter(target=note_target, active=True).count(), 1)

    def test_catalog_counts_library_targets_scope_items_and_admin_target_guards(self):
        doc = _sample_classical_yaml(source_id="CAT_POEM")
        self.staff.post(
            f"/api/admin/import?collection={self.col1.pk}",
            data=yaml.safe_dump(doc, allow_unicode=True).encode("utf-8"),
            content_type="application/yaml",
        )
        c_item = Item.objects.get(source_id="CAT_POEM")

        # collection_rows distinguishes items_total (1) vs target total (9) vs ready (7).
        rows = {c["id"]: c for c in catalog.collection_rows()}
        self.assertEqual(rows[self.col1.pk]["items_total"], 1)
        self.assertEqual(rows[self.col1.pk]["total"], 9)
        self.assertEqual(rows[self.col1.pk]["ready"], 7)

        # GET /api/scope/items returns lightweight summaries.
        sc_resp = self.learner.get(f"/api/scope/items?collections={self.col1.pk}")
        self.assertEqual(sc_resp.status_code, 200)
        sc_items = sc_resp.json()["items"]
        self.assertEqual(len(sc_items), 1)
        self.assertEqual(sc_items[0]["source_id"], "CAT_POEM")
        self.assertEqual(sc_items[0]["target_count"], 9)
        self.assertEqual(sc_items[0]["ready_count"], 7)
        self.assertEqual(sc_items[0]["genre"], "古诗词")
        self.assertEqual(self.learner.get("/api/scope/items?collections=99999").status_code, 400)

        # GET /api/library?manage=1 exposes nested targets for staff, hidden for learner.
        staff_lib = self.staff.get(f"/api/library?manage=1&collection={self.col1.pk}").json()
        entry = staff_lib["items"][0]
        self.assertEqual(entry["target_count"], 9)
        self.assertEqual(entry["ready_count"], 7)
        self.assertEqual(len(entry["targets"]), 9)
        learner_lib = self.learner.get(f"/api/library?manage=1&collection={self.col1.pk}").json()
        self.assertNotIn("targets", learner_lib["items"][0])
        self.assertNotIn("card", learner_lib["items"][0])

        # POST /api/admin/target enforces admin authorization and archived-parent guards.
        target = c_item.targets.get(key="gloss:u1:今宵")
        anon = Client()
        self.assertEqual(
            post(anon, "admin/target", {"id": target.pk, "action": "refresh"}).status_code, 401
        )
        self.assertEqual(
            post(self.learner, "admin/target", {"id": target.pk, "action": "refresh"}).status_code,
            403,
        )

        # Archive target -> reduces collection total & ready by 1; cannot refresh archived target.
        self.assertEqual(
            post(self.staff, "admin/target", {"id": target.pk, "action": "archive"}).status_code,
            200,
        )
        rows2 = {c["id"]: c for c in catalog.collection_rows()}
        self.assertEqual((rows2[self.col1.pk]["total"], rows2[self.col1.pk]["ready"]), (8, 6))
        self.assertEqual(
            post(self.staff, "admin/target", {"id": target.pk, "action": "refresh"}).status_code,
            400,
        )

        # Archive parent item -> cannot refresh or restore target under archived parent item!
        self.assertEqual(
            post(self.staff, "admin/item", {"id": c_item.pk, "action": "archive"}).status_code,
            200,
        )
        for blocked_action in ("refresh", "restore"):
            r_blk = post(
                self.staff, "admin/target", {"id": target.pk, "action": blocked_action}
            )
            self.assertEqual(r_blk.status_code, 400)
            self.assertIn("parent item", r_blk.json()["error"])

        # Restore parent item -> targets unarchived and counts restored without resurrecting removed targets.
        removed_target = Target.objects.create(
            item=c_item, key="removed:old", archived=True, order=999
        )
        self.assertEqual(
            post(self.staff, "admin/item", {"id": c_item.pk, "action": "restore"}).status_code,
            200,
        )
        removed_target.refresh_from_db()
        self.assertTrue(removed_target.archived)
        rows3 = {c["id"]: c for c in catalog.collection_rows()}
        self.assertEqual((rows3[self.col1.pk]["total"], rows3[self.col1.pk]["ready"]), (9, 7))

        # Edit passage attribution via POST /api/admin/item and redecompose action.
        p_item = Item.objects.create(
            collection=self.col1,
            kind="passage",
            title="早发白帝城",
            text="朝辞白帝彩云间，\n千里江陵一日还。",
        )
        ensure_default_target(p_item)
        r_red = post(
            self.staff, "admin/item", {"id": p_item.pk, "action": "redecompose"}
        )
        self.assertEqual(r_red.status_code, 200)
        self.assertEqual(r_red.json()["targets_added"], 2)
        self.assertEqual(r_red.json()["targets_archived"], 1)  # legacy:default archived

        r_edit = post(
            self.staff,
            "admin/item",
            {
                "id": p_item.pk,
                "action": "edit",
                "title": "早发白帝城",
                "text": "朝辞白帝彩云间，\n千里江陵一日还。",
                "attribution": {"author": "李白", "period": "唐"},
            },
        )
        self.assertEqual(r_edit.status_code, 200)
        self.assertTrue(p_item.targets.filter(key="attribution", archived=False).exists())

    def test_import_classical_and_refresh_cards_cli_commands(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            trans_dir = root / "translations" / "古诗词"
            comp_dir = root / "comprehension" / "古诗词"
            trans_dir.mkdir(parents=True)
            comp_dir.mkdir(parents=True)

            doc = _sample_classical_yaml(source_id="CLI_001")
            trans_yaml = {
                "schema_version": 1,
                "source_id": "CLI_001",
                "category": "古诗词",
                "title": doc["title"],
                "attribution": doc["attribution"],
                **doc["translation"],
            }
            comp_yaml = {
                "schema_version": 1,
                "source_id": "CLI_001",
                "category": "古诗词",
                "title": doc["title"],
                **doc["comprehension"],
            }
            (trans_dir / "CLI_001.yaml").write_text(
                yaml.safe_dump(trans_yaml, allow_unicode=True), encoding="utf-8"
            )
            (comp_dir / "CLI_001.yaml").write_text(
                yaml.safe_dump(comp_yaml, allow_unicode=True), encoding="utf-8"
            )

            # Dry run reports expected counts and does NOT write collection or items to DB.
            dry_out = io.StringIO()
            call_command(
                "import_classical",
                str(root),
                "--collection",
                "古文新集合",
                "--dry-run",
                stdout=dry_out,
            )
            self.assertIn("items +1 ~0 =0", dry_out.getvalue())
            self.assertFalse(Collection.objects.filter(name="古文新集合").exists())
            self.assertFalse(Item.objects.filter(source_id="CLI_001").exists())

            # Real paired import creates collection, item, deterministic cards, and LLM jobs.
            out1 = io.StringIO()
            call_command(
                "import_classical",
                str(root),
                "--collection",
                "古文新集合",
                stdout=out1,
            )
            self.assertIn("items +1 ~0 =0", out1.getvalue())
            self.assertTrue(Collection.objects.filter(name="古文新集合").exists())
            cli_item = Item.objects.get(source_id="CLI_001")
            self.assertEqual(cli_item.targets.count(), 9)
            self.assertEqual(Card.objects.filter(target__item=cli_item, active=True).count(), 7)

            # Second run is strictly idempotent (zero churn).
            out2 = io.StringIO()
            call_command(
                "import_classical",
                str(root),
                "--collection",
                "古文新集合",
                stdout=out2,
            )
            self.assertIn("items +0 ~0 =1; targets +0 ~0 -0; cards=0, jobs=0", out2.getvalue())

            # Unpaired file fails fast by default, succeeds with warning when --skip-unpaired is set.
            (trans_dir / "CLI_UNPAIRED.yaml").write_text(
                yaml.safe_dump({**trans_yaml, "source_id": "CLI_UNPAIRED"}, allow_unicode=True),
                encoding="utf-8",
            )
            with self.assertRaises(CommandError) as exc:
                call_command("import_classical", str(root), "--collection", "古文新集合")
            self.assertIn("CLI_UNPAIRED", str(exc.exception))

            warn_err = io.StringIO()
            skip_out = io.StringIO()
            call_command(
                "import_classical",
                str(root),
                "--collection",
                "古文新集合",
                "--skip-unpaired",
                stdout=skip_out,
                stderr=warn_err,
            )
            self.assertIn("CLI_UNPAIRED", warn_err.getvalue())
            self.assertIn("items +0 ~0 =1", skip_out.getvalue())

            # Merged single-file import also works cleanly.
            merged_file = root / "merged.yaml"
            merged_doc = _sample_classical_yaml(source_id="CLI_MERGED", title="乞巧合并")
            merged_doc["source"]["text"] = "七夕今宵看碧霄，\n牵牛织女渡河桥。（合并）"
            merged_file.write_text(
                yaml.safe_dump(merged_doc, allow_unicode=True), encoding="utf-8"
            )
            out_m = io.StringIO()
            call_command(
                "import_classical",
                str(merged_file),
                "--collection",
                str(self.col1.pk),
                stdout=out_m,
            )
            self.assertIn("items +1 ~0 =0", out_m.getvalue())
            self.assertTrue(Item.objects.filter(source_id="CLI_MERGED").exists())

            # Duplicate text under different source_ids in a new collection must fail in BOTH dry-run and real import.
            dup_dir = root / "dup_batch"
            dup_dir.mkdir()
            dup_a = _sample_classical_yaml(source_id="DUP_A", title="重复一")
            dup_a["source"]["text"] = "同一段古文用于重复冲突检测。"
            dup_b = _sample_classical_yaml(source_id="DUP_B", title="重复二")
            dup_b["source"]["text"] = "同一段古文用于重复冲突检测。"
            (dup_dir / "a.yaml").write_text(
                yaml.safe_dump(dup_a, allow_unicode=True), encoding="utf-8"
            )
            (dup_dir / "b.yaml").write_text(
                yaml.safe_dump(dup_b, allow_unicode=True), encoding="utf-8"
            )
            for extra_args in (["--dry-run"], []):
                with self.assertRaises(CommandError) as dup_exc:
                    call_command(
                        "import_classical",
                        str(dup_dir),
                        "--collection",
                        "重复检测集合",
                        *extra_args,
                    )
                self.assertIn("DUP_A", str(dup_exc.exception))
                self.assertIn("DUP_B", str(dup_exc.exception))
            self.assertFalse(Collection.objects.filter(name="重复检测集合").exists())

        # refresh_cards --kind classical queues card jobs for all active targets of classical items.
        rc_out = io.StringIO()
        call_command(
            "refresh_cards",
            "--kind",
            "classical",
            "--collection",
            "古文新集合",
            stdout=rc_out,
        )
        self.assertIn("Queued 9 refresh job(s).", rc_out.getvalue())

        # refresh_cards --redecompose --kind passage --all upgrades legacy:default passages cleanly!
        legacy_passage = Item.objects.create(
            collection=self.col1,
            kind="passage",
            title="春晓",
            text="春眠不觉晓，\n处处闻啼鸟。",
            payload={"attribution": {"author": "孟浩然", "period": "唐"}},
        )
        legacy_t = ensure_default_target(legacy_passage)
        Progress.objects.create(
            user=self.a, target=legacy_t, memory={"s": 1}, due=timezone.now()
        )
        dry_re = io.StringIO()
        call_command(
            "refresh_cards",
            "--redecompose",
            "--kind",
            "passage",
            "--all",
            "--dry-run",
            stdout=dry_re,
        )
        self.assertIn("would be redecomposed", dry_re.getvalue())
        self.assertEqual(legacy_passage.targets.count(), 1)

        re_out = io.StringIO()
        call_command(
            "refresh_cards",
            "--redecompose",
            "--kind",
            "passage",
            "--all",
            stdout=re_out,
        )
        self.assertIn("Redecomposed 1 item(s) synchronously", re_out.getvalue())
        legacy_t.refresh_from_db()
        self.assertTrue(legacy_t.archived)
        self.assertEqual(
            list(
                legacy_passage.targets.filter(archived=False)
                .order_by("order")
                .values_list("key", flat=True)
            ),
            ["line:1", "line:2", "attribution"],
        )
        self.assertEqual(
            Card.objects.filter(
                target__item=legacy_passage, target__archived=False, active=True
            ).count(),
            3,
        )
        # Historical Progress on legacy:default is preserved!
        self.assertTrue(Progress.objects.filter(user=self.a, target=legacy_t).exists())

        # refresh_cards --redecompose --kind knowledge --all queues decompose jobs.
        k_item = Item.objects.create(
            collection=self.col2, kind="knowledge", text="地球绕太阳公转。"
        )
        k_out = io.StringIO()
        call_command(
            "refresh_cards",
            "--redecompose",
            "--kind",
            "knowledge",
            "--all",
            stdout=k_out,
        )
        self.assertIn("queued 1 decompose job(s)", k_out.getvalue())
        self.assertTrue(
            Job.objects.filter(item=k_item, kind="decompose", state="queued").exists()
        )

    def test_knowledge_redecompose_archive_restore_does_not_revive_removed_targets(self):
        k_item = Item.objects.create(
            collection=self.col2,
            kind="knowledge",
            title="地球运动",
            text="地球自转产生昼夜交替，地球公转产生四季变化。",
        )
        t_old = Target.objects.create(
            item=k_item, key="core:old", dimension="core", order=0, archived=False
        )
        Card.objects.create(target=t_old, content=CONTENT, active=True)

        # Redecompose replaces core:old with core:new and archives core:old.
        r_re = post(self.staff, "admin/item", {"id": k_item.pk, "action": "redecompose"})
        self.assertEqual(r_re.status_code, 200)
        new_spec = [
            {
                "key": "new",
                "core_focus": "地球公转的影响",
                "concept_type": "single",
                "source_quote": "地球公转产生四季变化",
                "prompt": "地球公转产生___变化。",
                "answers": ["四季"],
                "explanation": "地球公转产生四季变化。",
            }
        ]
        with patch(
            "arena.ai.decompose_knowledge",
            return_value=(new_spec, {"card_model": "test"}),
        ):
            self.assertTrue(jobs.work_one())
        t_old.refresh_from_db()
        t_new = k_item.targets.get(key="core:new")
        self.assertTrue(t_old.archived)
        self.assertFalse(t_new.archived)

        # Archive (twice to ensure idempotency doesn't wipe snapshot) then restore:
        # core:old stays archived and absent from ready_targets(); core:new is ready again.
        self.assertEqual(
            post(self.staff, "admin/item", {"id": k_item.pk, "action": "archive"}).status_code,
            200,
        )
        self.assertEqual(
            post(self.staff, "admin/item", {"id": k_item.pk, "action": "archive"}).status_code,
            200,
        )
        self.assertEqual(
            post(self.staff, "admin/item", {"id": k_item.pk, "action": "restore"}).status_code,
            200,
        )
        t_old.refresh_from_db()
        t_new.refresh_from_db()
        self.assertTrue(t_old.archived)
        self.assertFalse(t_new.archived)
        k_item.refresh_from_db()
        self.assertNotIn("_archived_active_targets", k_item.payload)
        sc = selection.resolve_scope({"collections": [self.col2.pk]})
        ready_ids = set(selection.ready_targets(sc).values_list("pk", flat=True))
        self.assertIn(t_new.pk, ready_ids)
        self.assertNotIn(t_old.pk, ready_ids)

        # Archiving without a snapshot (e.g. external DB archive) queues decompose on restore
        # rather than reviving historical core:old.
        k_item.archived = True
        k_item.save(update_fields=["archived"])
        k_item.targets.update(archived=True)
        jobs_before = Job.objects.filter(item=k_item, kind="decompose").count()
        self.assertEqual(
            post(self.staff, "admin/item", {"id": k_item.pk, "action": "restore"}).status_code,
            200,
        )
        t_old.refresh_from_db()
        self.assertTrue(t_old.archived)
        self.assertEqual(
            Job.objects.filter(item=k_item, kind="decompose").count(), jobs_before + 1
        )


class TargetStudyDuelFeedbackTests(TestCase):
    def setUp(self):
        self.a = User.objects.create_user("alice36", first_name="Alice")
        self.b = User.objects.create_user("bea36", first_name="Bea")
        self.staff = User.objects.create_user("staff36", first_name="Staff", is_staff=True)
        self.ca, self.cb, self.cs = Client(), Client(), Client()
        for client, user in ((self.ca, self.a), (self.cb, self.b), (self.cs, self.staff)):
            client.force_login(user)
        self.col = Collection.objects.create(name="Classical")
        self.item = Item.objects.create(
            collection=self.col,
            kind="classical",
            title="示儿",
            text="死去元知万事空，但悲不见九州同。",
            payload={"genre": "poem", "source_id": "shier"},
        )
        self.open_qa_card = {
            "format": "open_qa",
            "prompt": "《示儿》表达了诗人怎样的情感？",
            "answer": "表达了诗人渴望国家统一的爱国情感。",
            "key_points": ["渴望统一", "爱国情感"],
            "explanation": "临终嘱托。",
        }
        self.cloze_card = {
            "format": "cloze",
            "prompt": "《示儿》中“死去元知万事空”的“元”意为___。",
            "answers": ["本来"],
            "explanation": "通“原”，本来。",
        }
        self.t_theme = Target.objects.create(
            item=self.item,
            key="theme:0",
            dimension="theme",
            question_format="open_qa",
            order=0,
        )
        self.c_theme = Card.objects.create(target=self.t_theme, content=self.open_qa_card)
        self.t_char = Target.objects.create(
            item=self.item,
            key="character:0",
            dimension="character",
            question_format="open_qa",
            order=1,
        )
        self.c_char = Card.objects.create(
            target=self.t_char,
            content={**self.open_qa_card, "prompt": "诗人临终前最挂念的是什么？"},
        )
        self.t_gloss = Target.objects.create(
            item=self.item,
            key="gloss:u1:0",
            dimension="gloss",
            question_format="cloze",
            order=2,
        )
        self.c_gloss = Card.objects.create(target=self.t_gloss, content=self.cloze_card)
        self.other_item = Item.objects.create(
            collection=self.col,
            kind="classical",
            title="题临安邸",
            text="山外青山楼外楼，西湖歌舞几时休？",
            payload={"genre": "poem", "source_id": "linandi"},
        )
        self.t_other = Target.objects.create(
            item=self.other_item,
            key="theme:0",
            dimension="theme",
            question_format="open_qa",
        )
        self.c_other = Card.objects.create(
            target=self.t_other,
            content={**self.open_qa_card, "prompt": "《题临安邸》讽刺了什么现象？"},
        )

    def test_classical_study_item_scope_open_qa_grading_and_independent_fsrs(self):
        start = post(
            self.ca,
            "study/start",
            {"collections": [self.col.pk], "items": [self.item.pk], "count": 10},
        ).json()
        self.assertEqual(start["total"], 3)
        session = Study.objects.get(user=self.a)
        self.assertEqual(
            set(session.cards), {self.c_theme.pk, self.c_char.pk, self.c_gloss.pk}
        )
        # Front keeps classical title and exposes format, dimension, target_id, genre.
        self.assertEqual(start["title"], "示儿")
        self.assertEqual(start["genre"], "poem")
        self.assertIn(start["format"], ("open_qa", "cloze"))
        self.assertIn(start["dimension"], ("theme", "character", "gloss"))
        self.assertIn(start["target_id"], (self.t_theme.pk, self.t_char.pk, self.t_gloss.pk))

        # open_qa quick recall threshold defaults to 15s and honors OPEN_QA_QUICK_SECONDS.
        qa_policy = content.policy_for("classical", "open_qa")
        self.assertEqual(
            [grade(qa_policy, self.open_qa_card, ["complete"], ms) for ms in (15000, 15001)],
            ["E", "D"],
        )
        self.assertEqual(grade(qa_policy, self.open_qa_card, ["partial"], 1000), "C")
        self.assertEqual(grade(qa_policy, self.open_qa_card, ["incorrect"], 1000), "B")
        with override_settings(OPEN_QA_QUICK_SECONDS=20):
            self.assertEqual(
                [grade(qa_policy, self.open_qa_card, ["complete"], ms) for ms in (19999, 20001)],
                ["E", "D"],
            )

        # Study two open_qa targets of the same classical item independently.
        Study.objects.filter(user=self.a).delete()
        study_row = Study.objects.create(
            user=self.a, cards=[self.c_theme.pk, self.c_char.pk]
        )
        with patch(
            "arena.ai.judge_audio",
            return_value=judge_ok(["complete"], kind="classical", mode="open_qa"),
        ):
            r1 = self.ca.post(
                "/api/study/act",
                {
                    "id": study_row.pk,
                    "position": 0,
                    "action": "speak",
                    "elapsed": 12000,
                    "audio": wav_file(),
                },
            ).json()
        self.assertEqual(r1["back"]["grade"], "E")
        self.assertEqual(r1["format"], "open_qa")
        self.assertEqual(r1["title"], "示儿")
        post(self.ca, "study/act", {"id": study_row.pk, "position": 0, "action": "next"})
        r2 = post(
            self.ca, "study/act", {"id": study_row.pk, "position": 1, "action": "forgot"}
        ).json()
        self.assertEqual(r2["back"]["grade"], "A")
        p_theme = Progress.objects.get(user=self.a, target=self.t_theme)
        p_char = Progress.objects.get(user=self.a, target=self.t_char)
        self.assertNotEqual(p_theme.pk, p_char.pk)
        self.assertGreater(p_theme.due, p_char.due)

    def test_instant_item_scoped_classical_duel_coverage_partial_and_matchmaking(self):
        extra_targets = []
        for idx in range(3):
            t = Target.objects.create(
                item=self.item,
                key=f"note:u{idx}:0",
                dimension="note",
                question_format="open_qa",
                order=3 + idx,
            )
            Card.objects.create(
                target=t,
                content={**self.open_qa_card, "prompt": f"注释题 {idx}"},
            )
            extra_targets.append(t)
        all_item_target_ids = {
            self.t_theme.pk,
            self.t_char.pk,
            self.t_gloss.pk,
            *(t.pk for t in extra_targets),
        }
        self.assertEqual(len(all_item_target_ids), 6)

        pk1 = post(
            self.ca,
            "arena/enter",
            {
                "collections": [self.col.pk],
                "items": [self.item.pk],
                "mode": "invite",
                "player": self.b.pk,
                "size": 5,
            },
        ).json()["room"]
        post(self.cb, f"arena/{pk1}/act", {"action": "accept"})
        duel1 = Duel.objects.get(pk=pk1)
        self.assertEqual(duel1.state, "ready")
        self.assertEqual(duel1.item_scope, [self.item.pk])
        self.assertFalse(Job.objects.exists())
        seen1 = set(duel1.rounds.values_list("target_id", flat=True))
        self.assertEqual(len(seen1), 5)
        self.assertTrue(seen1 <= all_item_target_ids)
        room1 = self.ca.get(f"/api/arena/{pk1}").json()
        self.assertEqual(room1["item_titles"], ["示儿"])
        duel1.rounds.update(outcome="no_point")
        Duel.objects.filter(pk=pk1).update(state="finished")

        pk2 = post(
            self.ca,
            "arena/enter",
            {
                "collections": [self.col.pk],
                "items": [self.item.pk],
                "mode": "invite",
                "player": self.b.pk,
                "size": 5,
            },
        ).json()["room"]
        post(self.cb, f"arena/{pk2}/act", {"action": "accept"})
        duel2 = Duel.objects.get(pk=pk2)
        seen2 = set(duel2.rounds.values_list("target_id", flat=True))
        unseen = all_item_target_ids - seen1
        self.assertEqual(len(unseen), 1)
        self.assertTrue(unseen <= seen2)
        Duel.objects.filter(pk=pk2).update(state="finished")

        # classical open_qa partial gets +3s overtake window; loses to complete inside 3s.
        now_ref = [timezone.now().replace(microsecond=0)]
        digest = hashlib.sha256(wav_file().read()).hexdigest()
        with patch("django.utils.timezone.now", side_effect=lambda: now_ref[0]):
            pk3 = Duel.objects.create(
                a=self.a,
                b=self.b,
                scope=[self.col.pk],
                item_scope=[self.item.pk],
                size=1,
                mode="invite",
                state="playing",
                ready_a=True,
                ready_b=True,
                clock=now_ref[0],
            ).pk
            Round.objects.create(
                duel_id=pk3,
                number=1,
                target=self.t_theme,
                card=self.c_theme,
                content=self.open_qa_card,
            )
            base = now_ref[0]
            now_ref[0] = base + timedelta(seconds=5)
            sub_a = post(
                self.ca, f"arena/{pk3}/act", {"number": 1, "action": "stop", "digest": digest}
            ).json()["submission"]
            with patch(
                "arena.ai.judge_audio",
                return_value=judge_ok(["partial"], kind="classical", mode="open_qa"),
            ):
                res_a = self.ca.post(
                    f"/api/arena/{pk3}/audio", {"submission": sub_a, "audio": wav_file()}
                ).json()
            self.assertEqual(res_a["state"], "playing")
            self.assertEqual(Submission.objects.get(pk=sub_a).status, "partial")
            self.assertEqual(res_a["format"], "open_qa")
            self.assertEqual(res_a["dimension"], "theme")
            self.assertEqual(res_a["target_id"], self.t_theme.pk)
            now_ref[0] = base + timedelta(seconds=7)
            sub_b = post(
                self.cb, f"arena/{pk3}/act", {"number": 1, "action": "stop", "digest": digest}
            ).json()["submission"]
            with patch(
                "arena.ai.judge_audio",
                return_value=judge_ok(["complete"], kind="classical", mode="open_qa"),
            ):
                res_b = self.cb.post(
                    f"/api/arena/{pk3}/audio", {"submission": sub_b, "audio": wav_file()}
                ).json()
            self.assertEqual((res_b["state"], res_b["point"]), ("reveal", self.b.pk))
            Duel.objects.filter(pk=pk3).update(state="finished")

        # passage recitation & attribution both treat partial as incorrect.
        p_col = Collection.objects.create(name="Recitation")
        p_item = Item.objects.create(
            collection=p_col,
            kind="passage",
            title="静夜思",
            text="床前明月光，\n疑是地上霜。",
            payload={"attribution": {"author": "李白", "period": "唐"}},
        )
        for dim in ("recitation", "attribution"):
            self.assertEqual(
                grade_submission(content.policy_for("passage", "cloze"), ["partial"]),
                "incorrect",
            )
            t = Target.objects.create(
                item=p_item, key=f"{dim}:0", dimension=dim, question_format="cloze"
            )
            c = Card.objects.create(
                target=t,
                content={
                    "format": "cloze",
                    "prompt": f"Prompt {dim} ___",
                    "answers": ["李白" if dim == "attribution" else "疑是地上霜"],
                    "explanation": "x",
                },
            )
            pk_p = Duel.objects.create(
                a=self.a,
                b=self.b,
                scope=[p_col.pk],
                size=1,
                mode="invite",
                state="playing",
                ready_a=True,
                ready_b=True,
                clock=timezone.now() - timedelta(seconds=1),
            ).pk
            Round.objects.create(duel_id=pk_p, number=1, target=t, card=c, content=c.content)
            sub_p = post(
                self.ca, f"arena/{pk_p}/act", {"number": 1, "action": "stop", "digest": digest}
            ).json()["submission"]
            with patch(
                "arena.ai.judge_audio",
                return_value=judge_ok(["partial"], kind="passage", mode=f"passage_{dim}"),
            ):
                self.ca.post(f"/api/arena/{pk_p}/audio", {"submission": sub_p, "audio": wav_file()})
            self.assertEqual(Submission.objects.get(pk=sub_p).status, "incorrect")
            Duel.objects.filter(pk=pk_p).update(state="finished")

        # Matchmaking intersects collections and checks ready Target count.
        self.assertTrue(
            post(
                self.ca,
                "arena/enter",
                {"collections": [self.col.pk, p_col.pk], "mode": "match", "minimum": 2, "maximum": 2},
            ).json()["queued"]
        )
        pk_m = post(
            self.cb,
            "arena/enter",
            {"collections": [p_col.pk], "mode": "match", "minimum": 2, "maximum": 2},
        ).json()["room"]
        m_duel = Duel.objects.get(pk=pk_m)
        self.assertEqual((m_duel.scope, m_duel.item_scope, m_duel.state), ([p_col.pk], [], "ready"))
        self.assertEqual(m_duel.rounds.count(), 2)

    def test_home_due_counts_ready_non_archived_targets(self):
        now = timezone.now()
        Progress.objects.create(user=self.a, target=self.t_theme, memory={}, due=now - timedelta(hours=1))
        t_arch = Target.objects.create(
            item=self.item, key="arch:0", dimension="note", question_format="open_qa", archived=True
        )
        Card.objects.create(target=t_arch, content=self.open_qa_card)
        Progress.objects.create(user=self.a, target=t_arch, memory={}, due=now - timedelta(hours=1))
        arch_item = Item.objects.create(
            collection=self.col, kind="classical", title="Old", text="旧", archived=True
        )
        t_parent_arch = Target.objects.create(
            item=arch_item, key="theme:0", dimension="theme", question_format="open_qa"
        )
        Card.objects.create(target=t_parent_arch, content=self.open_qa_card)
        Progress.objects.create(user=self.a, target=t_parent_arch, memory={}, due=now - timedelta(hours=1))
        t_no_card = Target.objects.create(
            item=self.item, key="nocard:0", dimension="note", question_format="open_qa"
        )
        Progress.objects.create(user=self.a, target=t_no_card, memory={}, due=now - timedelta(hours=1))
        tomorrow = timezone.make_aware(
            datetime.combine(timezone.localdate() + timedelta(days=1), datetime.min.time())
        )
        Progress.objects.create(user=self.a, target=self.t_char, memory={}, due=tomorrow)
        self.assertEqual(self.ca.get("/api/home").json()["due"], 1)

    def test_format_aware_feedback_export_admin_filter_and_legacy_rows(self):
        Study.objects.create(user=self.a, cards=[self.c_theme.pk, self.c_gloss.pk])
        for bad in ("too_many_blanks", "blank_too_long"):
            r = post(
                self.ca,
                "feedback",
                {"scene": "study", "card_id": self.c_theme.pk, "reasons": [bad]},
            )
            self.assertEqual(r.status_code, 400)
        r_ok = post(
            self.ca,
            "feedback",
            {
                "scene": "study",
                "card_id": self.c_theme.pk,
                "reasons": ["unclear_question", "answer_too_long", "trivial_point"],
            },
        )
        self.assertEqual(r_ok.status_code, 200)
        fb_qa = Feedback.objects.get()
        self.assertEqual(fb_qa.target_id, self.t_theme.pk)
        self.assertEqual(
            fb_qa.snapshot["target"],
            {
                "id": self.t_theme.pk,
                "key": "theme:0",
                "dimension": "theme",
                "question_format": "open_qa",
            },
        )

        for bad in ("unclear_question", "answer_too_long"):
            r = post(
                self.ca,
                "feedback",
                {"scene": "study", "card_id": self.c_gloss.pk, "reasons": [bad]},
            )
            self.assertEqual(r.status_code, 400)

        duel = Duel.objects.create(
            a=self.a, b=self.b, scope=[self.col.pk], size=1, mode="invite", state="finished"
        )
        turn = Round.objects.create(
            duel=duel, number=1, target=self.t_char, card=self.c_char, content=self.open_qa_card, outcome="no_point"
        )
        self.assertEqual(
            post(
                self.ca,
                "feedback",
                {"scene": "duel", "duel_id": duel.pk, "round_id": turn.pk, "reasons": ["too_many_blanks"]},
            ).status_code,
            400,
        )
        self.assertEqual(
            post(
                self.ca,
                "feedback",
                {"scene": "duel", "duel_id": duel.pk, "round_id": turn.pk, "reasons": ["unclear_question"]},
            ).status_code,
            200,
        )
        fb_duel = Feedback.objects.get(round=turn)
        self.assertEqual(fb_duel.target_id, self.t_char.pk)
        self.assertEqual(fb_duel.snapshot["target"]["question_format"], "open_qa")

        legacy_fb = Feedback.objects.create(
            user=self.a,
            item=self.item,
            target=None,
            scene="study",
            card=self.c_gloss,
            categories=["question"],
            reasons=["blank_too_long"],
            categories_csv=",question,",
            reasons_csv=",blank_too_long,",
            snapshot={"scene": "study", "card_id": self.c_gloss.pk, "content": {"prompt": "old ___"}},
        )
        filtered = self.cs.get("/api/admin/feedback?reason=unclear_question").json()
        self.assertEqual(filtered["total"], 2)
        self.assertNotIn(legacy_fb.pk, [row["id"] for row in filtered["feedback"]])
        all_rows = self.cs.get("/api/admin/feedback").json()
        self.assertEqual(all_rows["total"], 3)

        with tempfile.TemporaryDirectory() as tmp:
            out_filtered = Path(tmp) / "exp_filtered"
            out_all = Path(tmp) / "exp_all"
            call_command(
                "export_feedback", "--output", str(out_filtered), "--reason", "unclear_question", stdout=io.StringIO()
            )
            lines = [json.loads(line) for line in (out_filtered / "feedback.jsonl").read_text("utf-8").splitlines()]
            self.assertEqual({row["id"] for row in lines}, {fb_qa.pk, fb_duel.pk})
            call_command("export_feedback", "--output", str(out_all), stdout=io.StringIO())
            all_lines = [json.loads(line) for line in (out_all / "feedback.jsonl").read_text("utf-8").splitlines()]
            self.assertIn(legacy_fb.pk, {row["id"] for row in all_lines})

    def test_legacy_duels_render_safely_in_room_data_and_lobby(self):
        legacy_finished = Duel.objects.create(
            a=self.a, b=self.b, scope=[self.col.pk], size=1, mode="invite", state="finished", number=1
        )
        Round.objects.create(
            duel=legacy_finished,
            number=1,
            target=self.t_gloss,
            card=None,
            content={"prompt": "old ___", "answers": ["x"], "explanation": "y"},
            outcome="no_point",
        )
        legacy_cancelled = Duel.objects.create(
            a=self.a,
            b=self.b,
            scope=[self.col.pk],
            size=1,
            mode="invite",
            state="cancelled",
            message="Legacy cancelled.",
        )
        lobby = self.ca.get("/api/arena").json()
        self.assertEqual({r["id"] for r in lobby["history"]}, {legacy_finished.pk, legacy_cancelled.pk})
        fin = self.ca.get(f"/api/arena/{legacy_finished.pk}").json()
        self.assertEqual(fin["state"], "finished")
        self.assertEqual(fin["rounds"][0]["format"], "cloze")
        can = self.ca.get(f"/api/arena/{legacy_cancelled.pk}").json()
        self.assertEqual((can["state"], can["message"]), ("cancelled", "Legacy cancelled."))

    def test_legacy_ready_room_skips_blank_first_round_and_cancels_when_empty(self):
        now = timezone.now()
        duel = Duel.objects.create(
            a=self.a,
            b=self.b,
            scope=[self.col.pk],
            size=3,
            mode="invite",
            state="ready",
            clock=now + timedelta(minutes=5),
        )
        Round.objects.create(duel=duel, number=1, target=self.t_gloss, content=None)
        Round.objects.create(duel=duel, number=2, target=self.t_theme, content=self.open_qa_card)
        Round.objects.create(duel=duel, number=3, target=self.t_char, content=self.cloze_card)

        now_ref = [now]
        with patch("django.utils.timezone.now", side_effect=lambda: now_ref[0]):
            for client in (self.ca, self.cb):
                post(client, f"arena/{duel.pk}/act", {"action": "ready"})
            duel.refresh_from_db()
            self.assertEqual((duel.state, duel.number), ("playing", 2))
            self.assertEqual(Round.objects.get(duel=duel, number=1).outcome, "")

            # Round 2 plays cleanly (no prompt: null).
            base = duel.clock
            now_ref[0] = base
            playing2 = self.ca.get(f"/api/arena/{duel.pk}").json()
            self.assertEqual((playing2["state"], playing2["number"]), ("playing", 2))
            self.assertEqual(playing2["prompt"], self.open_qa_card["prompt"])

            # Round 2 reveal -> round 3 playing -> round 3 reveal -> finished (2 played, 1 failed).
            now_ref[0] = base + timedelta(seconds=30)
            self.assertEqual(self.ca.get(f"/api/arena/{duel.pk}").json()["state"], "reveal")
            now_ref[0] = base + timedelta(seconds=37)
            playing3 = self.ca.get(f"/api/arena/{duel.pk}").json()
            self.assertEqual((playing3["state"], playing3["number"]), ("playing", 3))
            self.assertEqual(playing3["prompt"], self.cloze_card["prompt"])
            now_ref[0] = base + timedelta(seconds=67)
            self.assertEqual(self.ca.get(f"/api/arena/{duel.pk}").json()["state"], "reveal")
            now_ref[0] = base + timedelta(seconds=74)
            fin = self.ca.get(f"/api/arena/{duel.pk}").json()
            self.assertEqual(
                (fin["state"], fin["requested"], fin["played"], fin["failed"]),
                ("finished", 3, 2, 1),
            )
            self.assertEqual([r["number"] for r in fin["rounds"]], [2, 3])
            self.assertEqual(Round.objects.get(duel=duel, number=1).outcome, "")

        # Legacy ready room where every round is blank cancels cleanly instead of playing null.
        empty_duel = Duel.objects.create(
            a=self.a,
            b=self.b,
            scope=[self.col.pk],
            size=1,
            mode="invite",
            state="ready",
            clock=now + timedelta(minutes=5),
        )
        Round.objects.create(duel=empty_duel, number=1, target=self.t_gloss, content=None)
        for client in (self.ca, self.cb):
            post(client, f"arena/{empty_duel.pk}/act", {"action": "ready"})
        empty_duel.refresh_from_db()
        self.assertEqual(empty_duel.state, "cancelled")
        self.assertEqual(
            empty_duel.message,
            "Question generation failed. Start a new match to try again.",
        )


class ClassicalCoverageEndToEndTests(TestCase):
    """End-to-end verification of classical YAML lifecycle, coverage duels, and passage attribution."""

    def setUp(self):
        self.admin, self.a, self.b = [
            User.objects.create_user(n, first_name=n, is_staff=n == "Admin")
            for n in ("Admin", "Alice", "Bea")
        ]
        self.ca, self.cb = Client(), Client()
        self.ca.force_login(self.a)
        self.cb.force_login(self.b)
        self.col = Collection.objects.create(name="ClassicalE2E")

    def _poem_doc(self, *, gloss_meaning="孤单的小船", extra_detail=False):
        details = [
            {
                "focus": "首句是如何营造江上氛围的？",
                "insight": "通过明月、孤舟、清风描绘出清幽孤寂的江夜画面。",
                "evidence_quote": "江月照孤舟，风清夜色幽。",
                "evidence_unit_ids": [1],
            }
        ]
        if extra_detail:
            details.append(
                {
                    "focus": "末句的“灯火”在情感表达上有什么作用？",
                    "insight": "以静夜孤灯反衬旅人离乡千里后的孤寂与愁思。",
                    "evidence_quote": "乡心千里远，灯火伴人愁。",
                    "evidence_unit_ids": [2],
                }
            )
        return {
            "schema_version": 1,
            "type": "classical",
            "source_id": "e2e_poem_night",
            "category": "古诗词",
            "title": "夜泊江畔",
            "attribution": {"author": "周行", "period": "唐"},
            "translation": {
                "units": [
                    {
                        "id": 1,
                        "original": "江月照孤舟，风清夜色幽。",
                        "translation": "江上的明月照着孤单的小船，清风吹拂，夜色清幽。",
                        "glosses": [{"term": "孤舟", "meaning": gloss_meaning}],
                        "notes": [
                            {"type": "写法", "explanation": "以明月衬托孤寂的江上夜景。"}
                        ],
                    },
                    {
                        "id": 2,
                        "original": "乡心千里远，灯火伴人愁。",
                        "translation": "思乡之情伸向千里之外，唯有灯火陪伴发愁的旅人。",
                        "glosses": [{"term": "乡心", "meaning": "思乡之情"}],
                    },
                ]
            },
            "comprehension": {
                "structure": [{"part": "全诗", "summary": "写景抒情。"}],
                "takeaways": ["体会古诗借景抒情的方法。"],
                "key_details": details,
                "theme": {
                    "core_message": "抒发旅人江夜独行的孤寂与思乡之情。",
                    "background": "作者夜泊江边时作。",
                    "evidence_unit_ids": [2],
                },
                "characters": [
                    {
                        "name": "旅人",
                        "traits": ["思乡", "孤寂"],
                        "analysis": "远离故乡，夜不能寐。",
                        "evidence_unit_ids": [2],
                    }
                ],
                "misconceptions": [
                    {
                        "myth": "全诗纯粹是在赞美热闹繁华的江边夜景。",
                        "correction": "诗歌以清幽静谧的夜景衬托思乡与孤寂之情。",
                        "evidence_unit_ids": [1, 2],
                    }
                ],
            },
        }

    def _prose_doc(self):
        return {
            "schema_version": 1,
            "type": "classical",
            "source_id": "e2e_prose_stream",
            "category": "文言文",
            "title": "闻泉记",
            "translation": {
                "units": [
                    {
                        "id": 1,
                        "original": "童子观之，复取之，曰：“泉清甚。”",
                        "translation": "少年观察它，又舀起它，说：“泉水非常清澈。”",
                        "glosses": [
                            {
                                "term": "之",
                                "occurrence": 1,
                                "meaning": "代词，指泉水",
                                "pinyin": "zhī",
                                "note": "作“观”的宾语",
                            },
                            {
                                "term": "之",
                                "occurrence": 2,
                                "meaning": "代词，指清泉",
                                "pinyin": "zhī",
                                "note": "作“取”的宾语",
                            },
                        ],
                    },
                    {
                        "id": 2,
                        "original": "友闻之而笑，乃共饮。",
                        "translation": "朋友听说了这件事就笑了，于是一起饮用泉水。",
                        "glosses": [
                            {
                                "term": "之",
                                "meaning": "代词，指童子赞美泉水的话",
                            }
                        ],
                    },
                ]
            },
            "comprehension": {
                "structure": [{"part": "全文", "summary": "记童子与友观泉。"}],
                "takeaways": ["理解多义虚词“之”的指代。"],
                "key_details": [
                    {
                        "focus": "朋友听闻童子的话后有什么反应？",
                        "insight": "朋友会心而笑并一同饮泉，说明同样喜爱清泉。",
                        "evidence_quote": "友闻之而笑，乃共饮。",
                        "evidence_unit_ids": [2],
                    }
                ],
                "theme": {"core_message": "表现少年与朋友亲近自然的乐趣。"},
            },
        }

    def test_full_classical_lifecycle_yaml_worker_study_upsert_and_multi_duel_coverage(self):
        # 1. Import poem via YAML API and prose via import_classical CLI.
        token = "e2e-import-secret"
        with patch.dict(os.environ, {"ARENA_IMPORT_TOKEN": token}):
            api_resp = Client().post(
                "/api/v1/items/import",
                data=yaml.safe_dump(
                    {"collection": self.col.pk, "items": [self._poem_doc()]},
                    allow_unicode=True,
                ).encode("utf-8"),
                content_type="application/yaml",
                HTTP_AUTHORIZATION=f"Bearer {token}",
            )
        self.assertEqual(api_resp.status_code, 200, api_resp.content)
        self.assertEqual(api_resp.json()["added"], 1)

        with tempfile.TemporaryDirectory() as tmp:
            prose_path = Path(tmp) / "prose.yaml"
            prose_path.write_text(
                yaml.safe_dump(self._prose_doc(), allow_unicode=True),
                encoding="utf-8",
            )
            call_command(
                "import_classical",
                str(prose_path),
                "--collection",
                self.col.name,
                stdout=io.StringIO(),
            )

        poem = Item.objects.get(collection=self.col, source_id="e2e_poem_night")
        prose = Item.objects.get(collection=self.col, source_id="e2e_prose_stream")
        # structure and takeaways are intentionally excluded as standalone targets in v1.
        for it in (poem, prose):
            keys = list(it.targets.values_list("key", flat=True))
            self.assertFalse(any("structure" in k or "takeaways" in k for k in keys))
        self.assertEqual(poem.targets.count(), 9)
        self.assertEqual(prose.targets.count(), 7)
        # Prose has zero pending LLM jobs; poem queues note + misconception.
        self.assertFalse(Job.objects.filter(item=prose).exists())
        self.assertEqual(Job.objects.filter(item=poem, kind="card", state="queued").count(), 2)
        self.assertEqual(
            Card.objects.filter(target__item=poem, active=True).count(), 7
        )
        self.assertEqual(
            Card.objects.filter(target__item=prose, active=True).count(), 7
        )

        # Publish poem's LLM-rendered note & misconception targets via worker.
        def fake_render(kind, ctx, target_dict, previous=None):
            dim = target_dict["dimension"]
            if dim == "note":
                return (
                    {
                        "format": "open_qa",
                        "prompt": "《夜泊江畔》中“江月照孤舟，风清夜色幽。”运用了怎样的表达方式？请结合诗句说明作用。",
                        "reference": "以明月衬托孤寂的江上夜景。",
                        "key_points": ["衬托", "孤寂"],
                        "explanation": "以明月衬托孤寂的江上夜景。",
                    },
                    {"card_model": "mock-card"},
                )
            return (
                {
                    "format": "open_qa",
                    "prompt": "针对《夜泊江畔》，有人认为“全诗纯粹是在赞美热闹繁华的江边夜景。”这种说法对吗？请结合全诗说明理由。",
                    "reference": "诗歌以清幽静谧的夜景衬托思乡与孤寂之情。",
                    "key_points": ["思乡", "孤寂"],
                    "explanation": "诗歌以清幽静谧的夜景衬托思乡与孤寂之情。",
                },
                {"card_model": "mock-card"},
            )

        with patch("arena.ai.render_target_card", side_effect=fake_render):
            self.assertTrue(jobs.work_one())
            self.assertTrue(jobs.work_one())
        self.assertEqual(
            list(Job.objects.filter(state="queued").values("state", "error")), []
        )
        self.assertEqual(
            Card.objects.filter(target__item=poem, active=True).count(), 9
        )

        # 2. Walk the entire API-created single-text study session (cloze + open_qa + feedback).
        snap = post(
            self.ca,
            "study/start",
            {"collections": [self.col.pk], "items": [poem.pk], "count": 20},
        ).json()
        self.assertEqual(snap["total"], 9)
        all_poem_target_ids = set(poem.targets.values_list("id", flat=True))
        seen_study_targets: set[int] = set()
        seen_study_formats: set[str] = set()
        graded_targets: dict[str, Target] = {}
        graded_cards: dict[str, Card] = {}
        while not snap.get("done"):
            self.assertEqual(snap["title"], "夜泊江畔")
            tid = snap["target_id"]
            cid = snap["card_id"]
            fmt = snap["format"]
            dim = snap["dimension"]
            seen_study_targets.add(tid)
            seen_study_formats.add(fmt)

            if fmt == "cloze" and "gloss" not in graded_targets:
                with patch(
                    "arena.ai.judge_audio",
                    return_value=judge_ok(["complete"], kind="classical", mode="semantic_cloze"),
                ):
                    acted = self.ca.post(
                        "/api/study/act",
                        {
                            "id": snap["id"],
                            "position": snap["position"],
                            "action": "speak",
                            "elapsed": 5000,
                            "audio": wav_file(),
                        },
                    ).json()
                self.assertEqual((acted["format"], acted["back"]["grade"]), ("cloze", "E"))
                self.assertEqual(
                    post(
                        self.ca,
                        "feedback",
                        {"scene": "study", "card_id": cid, "reasons": ["too_many_blanks"]},
                    ).status_code,
                    200,
                )
                # Repeating an already-reported reason on the same card returns 409.
                self.assertEqual(
                    post(
                        self.ca,
                        "feedback",
                        {"scene": "study", "card_id": cid, "reasons": ["too_many_blanks"]},
                    ).status_code,
                    409,
                )
                self.assertEqual(
                    post(
                        self.ca,
                        "feedback",
                        {"scene": "study", "card_id": cid, "reasons": ["unclear_question"]},
                    ).status_code,
                    400,
                )
                graded_targets["gloss"] = Target.objects.get(pk=tid)
                graded_cards["gloss"] = Card.objects.get(pk=cid)
            elif fmt == "open_qa" and dim == "unit_translation" and "unit_trans" not in graded_targets:
                with patch(
                    "arena.ai.judge_audio",
                    return_value=judge_ok(["complete"], kind="classical", mode="open_qa"),
                ):
                    acted = self.ca.post(
                        "/api/study/act",
                        {
                            "id": snap["id"],
                            "position": snap["position"],
                            "action": "speak",
                            "elapsed": 12000,
                            "audio": wav_file(),
                        },
                    ).json()
                self.assertEqual((acted["format"], acted["back"]["grade"]), ("open_qa", "E"))
                graded_targets["unit_trans"] = Target.objects.get(pk=tid)
                graded_cards["unit_trans"] = Card.objects.get(pk=cid)
            elif fmt == "open_qa" and dim == "theme" and "theme" not in graded_targets:
                with patch(
                    "arena.ai.judge_audio",
                    return_value=judge_ok(["complete"], kind="classical", mode="open_qa"),
                ):
                    acted = self.ca.post(
                        "/api/study/act",
                        {
                            "id": snap["id"],
                            "position": snap["position"],
                            "action": "speak",
                            "elapsed": 12000,
                            "audio": wav_file(),
                        },
                    ).json()
                self.assertEqual((acted["format"], acted["back"]["grade"]), ("open_qa", "E"))
                self.assertEqual(
                    post(
                        self.ca,
                        "feedback",
                        {"scene": "study", "card_id": cid, "reasons": ["unclear_question"]},
                    ).status_code,
                    200,
                )
                self.assertEqual(
                    post(
                        self.ca,
                        "feedback",
                        {"scene": "study", "card_id": cid, "reasons": ["too_many_blanks"]},
                    ).status_code,
                    400,
                )
                graded_targets["theme"] = Target.objects.get(pk=tid)
                graded_cards["theme"] = Card.objects.get(pk=cid)
            else:
                acted = post(
                    self.ca,
                    "study/act",
                    {"id": snap["id"], "position": snap["position"], "action": "forgot"},
                ).json()
                self.assertEqual(acted["back"]["grade"], "A")
                if "forgot" not in graded_targets:
                    graded_targets["forgot"] = Target.objects.get(pk=tid)
                    graded_cards["forgot"] = Card.objects.get(pk=cid)

            snap = post(
                self.ca,
                "study/act",
                {"id": snap["id"], "position": snap["position"], "action": "next"},
            ).json()

        self.assertEqual(seen_study_targets, all_poem_target_ids)
        self.assertEqual(seen_study_formats, {"cloze", "open_qa"})
        self.assertEqual(set(graded_targets), {"gloss", "unit_trans", "theme", "forgot"})

        t_gloss1 = Target.objects.get(item=poem, key="gloss:u1:孤舟")
        t_unit1 = Target.objects.get(item=poem, key="unit_trans:u1")
        t_theme = Target.objects.get(item=poem, key="theme")
        c_theme_before = Card.objects.get(target=t_theme, active=True).pk

        # Snapshot all 9 Progress rows before re-import.
        progress_before = {
            p.target_id: (p.pk, p.due, p.memory)
            for p in Progress.objects.filter(user=self.a, target__item=poem)
        }
        self.assertEqual(len(progress_before), 9)

        # 3. Re-import updated poem YAML revising one gloss and adding one key_detail.
        revised_poem = self._poem_doc(gloss_meaning="独自漂泊的小船", extra_detail=True)
        with patch.dict(os.environ, {"ARENA_IMPORT_TOKEN": token}):
            upd_resp = Client().post(
                "/api/v1/items/import",
                data=yaml.safe_dump(
                    {"collection": self.col.pk, "items": [revised_poem]},
                    allow_unicode=True,
                ).encode("utf-8"),
                content_type="application/yaml",
                HTTP_AUTHORIZATION=f"Bearer {token}",
            )
        self.assertEqual(upd_resp.status_code, 200, upd_resp.content)
        upd_data = upd_resp.json()
        self.assertEqual((upd_data["added"], upd_data["updated"]), (0, 1))
        self.assertEqual((upd_data["targets_added"], upd_data["targets_updated"]), (1, 2))
        self.assertEqual(Card.objects.get(target=t_theme, active=True).pk, c_theme_before)
        self.assertIn(
            "孤舟：独自漂泊的小船",
            Card.objects.get(target=t_unit1, active=True).content["key_points"],
        )
        self.assertEqual(
            Card.objects.get(target=t_gloss1, active=True).content["answers"],
            ["独自漂泊的小船"],
        )
        progress_after = {
            p.target_id: (p.pk, p.due, p.memory)
            for p in Progress.objects.filter(user=self.a, target__item=poem)
        }
        self.assertEqual(progress_after, progress_before)

        # Re-importing the exact same revised YAML produces zero churn.
        with patch.dict(os.environ, {"ARENA_IMPORT_TOKEN": token}):
            noop_resp = Client().post(
                "/api/v1/items/import",
                data=yaml.safe_dump(
                    {"collection": self.col.pk, "items": [revised_poem]},
                    allow_unicode=True,
                ).encode("utf-8"),
                content_type="application/yaml",
                HTTP_AUTHORIZATION=f"Bearer {token}",
            )
        self.assertEqual(noop_resp.status_code, 200, noop_resp.content)
        self.assertEqual(
            noop_resp.json(),
            {
                "added": 0,
                "updated": 0,
                "skipped": 1,
                "targets_added": 0,
                "targets_updated": 0,
                "targets_archived": 0,
            },
        )

        # 4. Play 4 real 5-question duels via enter -> accept -> ready -> test clock -> finished recap.
        # Under seed(10), matches 1-2 pick 2-3 splits, leaving 6 unseen poem vs 1 unseen prose
        # targets so match 3 exercises the 4-1 depletion split.
        all_ready_ids = set(
            Target.objects.filter(
                item__collection=self.col, archived=False, cards__active=True
            ).values_list("id", flat=True)
        )
        self.assertEqual(len(all_ready_ids), 17)
        target_to_item = dict(
            Target.objects.filter(pk__in=all_ready_ids).values_list("id", "item_id")
        )
        seen_ids: set[int] = set()
        saw_depletion = False
        now_ref = [timezone.now().replace(microsecond=0)]
        rng_state = random.getstate()
        random.seed(10)
        try:
            with patch("django.utils.timezone.now", side_effect=lambda: now_ref[0]):
                for match_idx in range(4):
                    unseen_before = all_ready_ids - seen_ids
                    unseen_poem = sum(1 for tid in unseen_before if target_to_item[tid] == poem.pk)
                    unseen_prose = sum(1 for tid in unseen_before if target_to_item[tid] == prose.pk)

                    pk = post(
                        self.ca,
                        "arena/enter",
                        {
                            "collections": [self.col.pk],
                            "mode": "invite",
                            "player": self.b.pk,
                            "size": 5,
                        },
                    ).json()["room"]
                    self.assertEqual(
                        post(self.cb, f"arena/{pk}/act", {"action": "accept"}).status_code, 200
                    )
                    room = self.ca.get(f"/api/arena/{pk}").json()
                    self.assertEqual(room["state"], "ready")
                    post(self.ca, f"arena/{pk}/act", {"action": "ready"})
                    post(self.cb, f"arena/{pk}/act", {"action": "ready"})

                    # Walk all 5 rounds through the real clock -> reveal -> finished path.
                    start_clock = now_ref[0] + timedelta(seconds=3)
                    for r_idx in range(5):
                        round_start = start_clock + timedelta(seconds=r_idx * 37)
                        now_ref[0] = round_start
                        playing = self.ca.get(f"/api/arena/{pk}").json()
                        self.assertEqual((playing["state"], playing["number"]), ("playing", r_idx + 1))
                        now_ref[0] = round_start + timedelta(seconds=30)
                        reveal = self.ca.get(f"/api/arena/{pk}").json()
                        self.assertEqual((reveal["state"], reveal["outcome"]), ("reveal", "no_point"))
                        now_ref[0] = round_start + timedelta(seconds=37)
                        after = self.ca.get(f"/api/arena/{pk}").json()
                        if r_idx < 4:
                            self.assertEqual((after["state"], after["number"]), ("playing", r_idx + 2))
                        else:
                            fin = after

                    self.assertEqual((fin["state"], fin["played"]), ("finished", 5))
                    picked_ids = [r["target_id"] for r in fin["rounds"]]
                    self.assertEqual(len(picked_ids), 5)
                    self.assertEqual(len(set(picked_ids)), 5)

                    if match_idx < 3:
                        self.assertTrue(set(picked_ids).isdisjoint(seen_ids))
                        item_counts = {}
                        for tid in picked_ids:
                            iid = target_to_item[tid]
                            item_counts[iid] = item_counts.get(iid, 0) + 1
                        min_avail = min(unseen_poem, unseen_prose)
                        expected_small = min(2, min_avail)
                        expected_counts = (
                            [5] if expected_small == 0 else [expected_small, 5 - expected_small]
                        )
                        if min_avail < 2:
                            saw_depletion = True
                        self.assertEqual(sorted(item_counts.values()), expected_counts)
                    else:
                        # 4th duel must draw both remaining unseen targets before repeating.
                        self.assertEqual(len(unseen_before), 2)
                        self.assertTrue(unseen_before <= set(picked_ids))
                    seen_ids.update(picked_ids)
                    now_ref[0] += timedelta(seconds=5)
        finally:
            random.setstate(rng_state)

        self.assertTrue(saw_depletion)
        self.assertEqual(seen_ids, all_ready_ids)

    def test_passage_with_attribution_full_lifecycle_api_study_and_strict_duel(self):
        token = "e2e-passage-secret"
        payload = {
            "collection": self.col.pk,
            "items": [
                {
                    "type": "passage",
                    "title": "山中闻笛",
                    "text": "清风吹翠竹，\n远笛入云端。",
                    "attribution": {"author": "林风", "period": "宋", "source": "山居集"},
                }
            ],
        }
        with patch.dict(os.environ, {"ARENA_IMPORT_TOKEN": token}):
            resp = Client().post(
                "/api/v1/items/import",
                data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                content_type="application/json",
                HTTP_AUTHORIZATION=f"Bearer {token}",
            )
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(resp.json()["added"], 1)
        item = Item.objects.get(collection=self.col, kind="passage", title="山中闻笛")
        self.assertFalse(Job.objects.filter(item=item).exists())
        self.assertEqual(item.targets.count(), 3)

        # Study through the real study/start -> study/act seam:
        # hide title on front, reveal on back, exact_term for attribution and verbatim for recitation.
        snap = post(
            self.ca,
            "study/start",
            {"collections": [self.col.pk], "items": [item.pk], "count": 10},
        ).json()
        self.assertEqual(snap["total"], 3)
        seen_dims: set[str] = set()
        while not snap.get("done"):
            self.assertNotIn("title", snap)
            dim = snap["dimension"]
            seen_dims.add(dim)
            expected_mode = "exact_term" if dim == "attribution" else "verbatim"
            card = Card.objects.get(pk=snap["card_id"])
            mock_units = ["partial"] * len(card.content["answers"])
            with patch.dict(os.environ, {"VOICE_MODEL": "test-voice-model"}), patch(
                "arena.ai.request_json", return_value={"units": mock_units}
            ):
                r_study = self.ca.post(
                    "/api/study/act",
                    {
                        "id": snap["id"],
                        "position": snap["position"],
                        "action": "speak",
                        "elapsed": 4000,
                        "audio": wav_file(),
                    },
                ).json()
            self.assertEqual(r_study["title"], "山中闻笛")
            self.assertEqual(r_study["back"]["grade"], "C")
            rev = Review.objects.filter(user=self.a, card=card).order_by("-id").first()
            self.assertEqual(rev.meta["judge_mode"], expected_mode)
            snap = post(
                self.ca,
                "study/act",
                {"id": snap["id"], "position": snap["position"], "action": "next"},
            ).json()
        self.assertEqual(seen_dims, {"attribution", "recitation"})

        # Play two real 3-round duels via invite -> accept -> ready -> stop/audio:
        # partial scores incorrect (0 points), complete scores correct (1 point) for both modes.
        digest = hashlib.sha256(wav_file().read()).hexdigest()
        now_ref = [timezone.now().replace(microsecond=0)]
        with patch("django.utils.timezone.now", side_effect=lambda: now_ref[0]):
            for grade_word, expected_status, expect_point in (
                ("partial", "incorrect", False),
                ("complete", "correct", True),
            ):
                pk = post(
                    self.ca,
                    "arena/enter",
                    {
                        "collections": [self.col.pk],
                        "items": [item.pk],
                        "mode": "invite",
                        "player": self.b.pk,
                        "size": 3,
                    },
                ).json()["room"]
                self.assertEqual(
                    post(self.cb, f"arena/{pk}/act", {"action": "accept"}).status_code, 200
                )
                post(self.ca, f"arena/{pk}/act", {"action": "ready"})
                post(self.cb, f"arena/{pk}/act", {"action": "ready"})

                round_start = now_ref[0] + timedelta(seconds=3)
                dims_seen: set[str] = set()
                for r_idx in range(3):
                    now_ref[0] = round_start + timedelta(seconds=2)
                    playing = self.ca.get(f"/api/arena/{pk}").json()
                    self.assertEqual((playing["state"], playing["number"]), ("playing", r_idx + 1))
                    dim = playing["dimension"]
                    dims_seen.add(dim)
                    expected_mode = "exact_term" if dim == "attribution" else "verbatim"
                    mock_units = [grade_word] * len(
                        Target.objects.get(pk=playing["target_id"])
                        .cards.get(active=True)
                        .content["answers"]
                    )
                    sub_id = post(
                        self.ca,
                        f"arena/{pk}/act",
                        {"number": r_idx + 1, "action": "stop", "digest": digest},
                    ).json()["submission"]
                    with patch.dict(os.environ, {"VOICE_MODEL": "test-voice-model"}), patch(
                        "arena.ai.request_json", return_value={"units": mock_units}
                    ):
                        audio_resp = self.ca.post(
                            f"/api/arena/{pk}/audio",
                            {"submission": sub_id, "audio": wav_file()},
                        )
                    self.assertEqual(audio_resp.status_code, 200)
                    audio_data = audio_resp.json()
                    sub = Submission.objects.get(pk=sub_id)
                    self.assertEqual(sub.meta["judge_mode"], expected_mode)
                    self.assertEqual(sub.status, expected_status)
                    if expect_point:
                        self.assertEqual(audio_data["state"], "reveal")
                        self.assertEqual(audio_data["point"], self.a.pk)
                        reveal_start = now_ref[0]
                    else:
                        self.assertEqual(audio_data["state"], "playing")
                        now_ref[0] = round_start + timedelta(seconds=30)
                        reveal = self.ca.get(f"/api/arena/{pk}").json()
                        self.assertEqual((reveal["state"], reveal["point"]), ("reveal", None))
                        reveal_start = now_ref[0]
                    now_ref[0] = reveal_start + timedelta(seconds=7)
                    after = self.ca.get(f"/api/arena/{pk}").json()
                    if r_idx == 2:
                        self.assertEqual(after["state"], "finished")
                    round_start = now_ref[0]
                self.assertEqual(dims_seen, {"attribution", "recitation"})
                now_ref[0] += timedelta(seconds=5)
