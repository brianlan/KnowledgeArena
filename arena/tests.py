import io
import hashlib
import wave
from datetime import timedelta
from unittest.mock import patch

from django.contrib.auth.models import User
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client, TestCase
from django.utils import timezone

from . import ai, jobs
from .duels import advance, maintain_rooms
from .models import (
    Card,
    Collection,
    Duel,
    Item,
    Job,
    Progress,
    Review,
    Round,
    Study,
    Submission,
    Ticket,
)
from .practice import grade

CONTENT = {
    "prompt": "Water forms from ___ and ___.",
    "answers": ["hydrogen", "oxygen"],
    "explanation": "Both elements form water.",
}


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
        self.card = Card.objects.create(item=self.item, content=CONTENT)
        self.scope = {"collections": [self.collection.pk]}

    def test_import_authority_csv_atomicity_and_duplicate(self):
        rows = {
            "collection": self.collection.pk,
            "items": [{"type": "passage", "text": "Line one\nLine two"}],
        }
        self.assertEqual(post(self.ca, "admin/import", rows).status_code, 403)
        self.assertEqual(
            post(self.staff, "admin/import", rows).json(), {"added": 1, "skipped": 0}
        )
        self.assertEqual(
            post(self.staff, "admin/import", rows).json(), {"added": 0, "skipped": 1}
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
        self.assertTrue(
            Item.objects.filter(text="Line 1\nLine 2", title="Test").exists()
        )
        self.assertEqual(Job.objects.count(), 2)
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
        self.assertEqual(r.json(), {"added": 1, "skipped": 0})

    def test_generation_preserves_old_card_on_failure_and_superseded_job(self):
        self.assertEqual(
            post(
                self.staff, "admin/item", {"action": "refresh", "id": self.item.id}
            ).status_code,
            200,
        )
        with patch("arena.ai.generate", side_effect=ai.ModelError("Unavailable")):
            jobs.work_one()
        self.card.refresh_from_db()
        self.assertTrue(self.card.active)
        post(self.staff, "admin/item", {"action": "refresh", "id": self.item.id})
        Job.objects.update(available=timezone.now())
        with patch("arena.ai.generate", return_value=CONTENT):
            jobs.work_one()
            jobs.work_one()
        self.assertEqual(Job.objects.filter(state="obsolete").count(), 1)
        self.assertEqual(Card.objects.filter(active=True).count(), 1)
        self.assertEqual(Card.objects.filter(item=self.item).count(), 2)
        self.assertEqual(self.ca.get("/api/home").json()["collections"][0]["total"], 1)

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
            item=self.item, content={**CONTENT, "prompt": "Fresh ___ and ___."}
        )
        newer = Item.objects.create(
            collection=self.collection, text="New", kind="knowledge"
        )
        Card.objects.create(item=newer, content=CONTENT)
        self.assertEqual(
            post(self.ca, "study/start", {**self.scope, "count": 1}).json()["prompt"],
            replacement.content["prompt"],
        )
        self.assertEqual(Progress.objects.count(), 1)
        self.assertEqual(self.study()["total"], 2)

    def test_study_count_sampling_shuffle_and_validation(self):
        items = [
            Item.objects.create(
                collection=self.collection, text=f"Fresh {i}", kind="knowledge"
            )
            for i in range(24)
        ]
        cards = [self.card] + [
            Card.objects.create(item=i, content=CONTENT) for i in items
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
            user=self.a, item=self.item, memory={}, due=timezone.now() + timedelta(days=1)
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
                item=card.item,
                memory={},
                due=timezone.now() - timedelta(minutes=i + 1),
            )
        due_ids = [c.id for c in reversed(cards)]  # earliest due first

        # With the final shuffle disabled, requesting fewer cards than there
        # are due proves that only the earliest-due ones are capped in, by due
        # time rather than ID.
        with patch("arena.practice.random.shuffle", lambda picked: None):
            response = post(self.ca, "study/start", {**self.scope, "count": 5})
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json()["total"], 5)
            self.assertEqual(Study.objects.get(user=self.a).cards, due_ids[:5])

        # Mixed due + fresh selection with controlled randomness: two starts on
        # the same pool draw different fresh pairs, so no fixed slice can stand
        # in for random.sample. The shuffle fake reverses the selection, so
        # each exact saved order proves due-first filling, sample-driven fresh
        # membership, and a genuinely shuffled final list.
        Progress.objects.filter(item__in=[c.item for c in cards[20:]]).delete()
        fresh_ids = sorted(c.id for c in cards[20:])
        for sampled in (fresh_ids[-2:], (fresh_ids[0], fresh_ids[2])):
            with patch(
                "arena.practice.random.sample",
                lambda population, k, pair=sampled: list(pair)[:k],
            ), patch("arena.practice.random.shuffle", lambda picked: picked.reverse()):
                response = post(self.ca, "study/start", {**self.scope, "count": 22})
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.json()["total"], 22)
                selection = due_ids[5:] + list(sampled)
                self.assertEqual(
                    Study.objects.get(user=self.a).cards, list(reversed(selection))
                )

    @patch(
        "arena.ai.judge",
        side_effect=[ai.ModelError("unavailable"), ["partial", "complete"]],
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
        self.assertEqual(
            [grade(["complete"] * 2, n) for n in (15000, 15001)], ["E", "D"]
        )
        self.assertEqual(grade(["partial", "incorrect"], 1), "B")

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
        with patch("arena.ai.generate", return_value=CONTENT):
            self.assertTrue(jobs.work_one())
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

    @patch("arena.ai.judge", return_value=["complete", "complete"])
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
        with patch("arena.ai.judge") as model:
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

    @patch("arena.ai.generate", return_value=CONTENT)
    def test_multi_round_match_waits_for_all_questions(self, generate):
        for n in range(4):
            item = Item.objects.create(
                collection=self.collection, kind="knowledge", text=f"Extra item {n}"
            )
            Card.objects.create(item=item, content=CONTENT)
        pk = post(
            self.ca,
            "arena/enter",
            {**self.scope, "mode": "invite", "player": self.b.pk, "size": 5},
        ).json()["room"]
        post(self.cb, f"arena/{pk}/act", {"action": "accept"})
        for generated in range(5):
            data = self.ca.get(f"/api/arena/{pk}").json()
            self.assertEqual(data["state"], "generating")
            self.assertEqual(data["generated"], generated)
            self.assertIsNone(data["clock"])
            self.assertTrue(jobs.work_one())
        self.assertEqual(self.ca.get(f"/api/arena/{pk}").json()["state"], "ready")
        self.assertEqual(generate.call_count, 5)
        for client in (self.ca, self.cb):
            post(client, f"arena/{pk}/act", {"action": "ready"})
        for number in range(1, 6):
            Duel.objects.filter(pk=pk).update(clock=timezone.now() - timedelta(seconds=1))
            data = self.ca.get(f"/api/arena/{pk}").json()
            self.assertEqual((data["state"], data["number"]), ("playing", number))
            self.assertEqual(data["prompt"], CONTENT["prompt"])
            Duel.objects.filter(pk=pk).update(clock=timezone.now() - timedelta(seconds=31))
            self.assertEqual(self.ca.get(f"/api/arena/{pk}").json()["back"], CONTENT)
            self.settle(pk)
        self.assertEqual(self.ca.get(f"/api/arena/{pk}").json()["state"], "finished")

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

    @patch("arena.ai.generate", return_value=CONTENT)
    def test_duel_returns_round_collection_without_item_title(self, generate):
        self.item.title = "Water formula"
        self.item.save(update_fields=["title"])
        poetry = Collection.objects.create(name="Poetry")
        poem = Item.objects.create(
            collection=poetry,
            kind="passage",
            title="早发白帝城",
            text="两岸猿声啼不住，\n轻舟已过万重山。",
        )
        Card.objects.create(item=poem, content=CONTENT)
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
        self.assertTrue(jobs.work_one())
        self.assertTrue(jobs.work_one())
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
            turn = Round.objects.select_related("item__collection").get(
                duel_id=pk, number=number
            )
            playing = self.ca.get(f"/api/arena/{pk}").json()
            self.assertEqual(playing["state"], "playing")
            self.assertEqual(playing["collection"], turn.item.collection.name)
            self.assertNotIn("title", playing)
            seen.add((turn.item.kind, playing["collection"]))
            Duel.objects.filter(pk=pk).update(clock=timezone.now() - timedelta(seconds=31))
            reveal = self.ca.get(f"/api/arena/{pk}").json()
            self.assertEqual(reveal["state"], "reveal")
            self.assertEqual(reveal["collection"], turn.item.collection.name)
            self.assertNotIn("title", reveal)
            final = self.settle(pk)
        self.assertEqual(final["state"], "finished")
        self.assertEqual(final["collection"], turn.item.collection.name)
        self.assertNotIn("title", final)
        self.assertEqual(seen, {("knowledge", "Science"), ("passage", "Poetry")})
