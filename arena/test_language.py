import html
import json
import os
import re
import time
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from unittest import skipUnless
from unittest.mock import patch

from django.contrib.auth.models import User
from django.contrib.staticfiles.testing import StaticLiveServerTestCase
from django.db import OperationalError, transaction
from django.test import Client, TestCase, override_settings
from django.utils import timezone

from . import ai
from .models import (
    Card,
    Collection,
    Duel,
    Feedback,
    Item,
    Job,
    LanguagePreference,
    Round,
    Submission,
    Target,
    ensure_default_target,
)
from .tests import post


@override_settings(PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"])
class LanguageTests(TestCase):
    def test_default_and_account_precedence(self):
        user = User.objects.create_user("learner", password="test-password")
        creds = {"username": user.username, "password": "test-password"}
        client = Client()
        self.assertContains(client.get("/", HTTP_ACCEPT_LANGUAGE="en"), 'lang="zh-CN"')
        client.cookies["arena_language"] = "en"
        self.assertContains(client.get("/"), 'lang="en"')
        post(client, "login", creds)
        self.assertEqual(client.get("/api/me").json()["user"]["language"], "en")
        other = Client()
        post(other, "login", creds)
        self.assertContains(other.get("/"), 'lang="en"')
        post(other, "language", {"language": "zh-CN"})
        self.assertContains(client.get("/"), 'lang="zh-CN"')
        self.assertEqual(client.get("/api/me").json()["user"]["language"], "zh-CN")

    def test_preference_belongs_to_signed_in_user(self):
        first, second = [User.objects.create_user(name) for name in ("one", "two")]
        self.assertEqual(
            post(self.client, "language", {"language": "en"}).status_code, 401
        )
        self.client.force_login(first)
        self.assertEqual(self.client.get("/api/me").json()["user"]["language"], "zh-CN")
        self.assertEqual(
            post(self.client, "language", {"language": []}).status_code, 400
        )
        self.assertFalse(LanguagePreference.objects.exists())
        result = post(self.client, "language", {"user": second.id, "language": "en"})
        self.assertEqual(result.json(), {"language": "en"})
        self.assertFalse(LanguagePreference.objects.filter(user=second).exists())

    def test_feedback_drawer_strings_have_chinese_translations(self):
        base = Path(__file__).parent / "static" / "arena"
        markup = set()
        prose = set()
        for name in ("core.js", "feedback.js", "study.js", "admin.js", "app.js", "arena.js"):
            source = (base / name).read_text()
            for pattern in (
                r'data-msg="([^"]+)"',
                r"data-msg>([^<]+)<",
                r"label: '([^']+)'",
            ):
                markup.update(
                    key
                    for key in re.findall(pattern, source)
                    # Template fragments such as ${esc(...)} are computed at
                    # render time; attribute entities decode to the real key.
                    if "${" not in key
                )
            for pattern in (
                r"\bmsg\('([^']+)'",
                r"\btext\('([^']+)'",
                r"\bnotify\('([^']+)'",
                r"setMessage\([^,]+,\s*'([^']+)'",
                r"\bfield\('([^']+)'",
                r"\? '([^']+)'\s*:\s*'([^']+)'",
            ):
                for match in re.findall(pattern, source):
                    prose.update(match if isinstance(match, tuple) else [match])
            # Dynamic keys are prose-looking; bare identifiers such as the
            # 'recording'/'accent' class names never need translations, and
            # HTML fragments captured from ternaries are not message keys.
            prose = {
                key
                for key in prose
                if re.search(r"\w", key)
                and (" " in key or not key.isascii())
                and "<" not in key
                and ">" not in key
            }
        keys = markup | prose
        zh_keys = set()
        for quoted, identifier in re.findall(
            r"^\s*(?:'((?:[^'\\]|\\.)*)'|([A-Za-z_$][\w$]*))\s*:",
            (base / "zh.js").read_text(),
            re.M,
        ):
            zh_keys.add(quoted or identifier)
        missing = sorted(
            {u for u in (html.unescape(k) for k in keys - zh_keys) if u not in zh_keys}
        )
        self.assertEqual(missing, [])



@skipUnless(
    os.environ.get("ARENA_TEST_BROWSER"),
    "Set ARENA_TEST_BROWSER to a Chromium executable",
)
@override_settings(PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"])
class LanguageBrowserTests(StaticLiveServerTestCase):
    def setUp(self):
        self.admin = User.objects.create_user(
            "teacher", first_name="Home", password="test-password", is_staff=True
        )
        self.student = User.objects.create_user(
            "learner", first_name="Study", password="test-password"
        )
        self.collection = Collection.objects.create(name="Library", tags=["Ready"])
        self.item = Item.objects.create(
            collection=self.collection, kind="knowledge", title="Sign in", text="Ready"
        )
        self.content = {
            "prompt": "Say ___ aloud.",
            "answers": ["Ready"],
            "explanation": "Sign in",
        }
        self.target = ensure_default_target(self.item)
        Card.objects.create(target=self.target, content=self.content)

    def open_browser(self):
        from playwright.sync_api import sync_playwright, expect

        self.expect = expect
        driver = sync_playwright().start()
        self.addCleanup(driver.stop)
        self.browser = driver.chromium.launch(
            executable_path=os.environ["ARENA_TEST_BROWSER"],
            args=[
                "--use-fake-device-for-media-stream",
                "--use-fake-ui-for-media-stream",
            ],
        )
        self.addCleanup(self.browser.close)

    def page(self, url, width):
        page = self.browser.new_page(
            locale="en-US",
            viewport={"width": width, "height": 820},
            permissions=["microphone"],
        )
        page.goto(url)
        self.expect(page.locator("#language")).to_be_visible()
        return page

    def switch(self, page, lang):
        page.locator("#language").select_option(lang)
        self.expect(page.locator("html")).to_have_attribute("lang", lang)

    def press_chip(self, page, code):
        # A 700ms poll re-render can outrace a chip click under load; retry
        # until the selection is visibly pressed instead of assuming one click.
        chip = page.locator(f'.feedback-panel .chip[data-code="{code}"]')
        deadline = time.time() + 5
        while time.time() < deadline and chip.get_attribute("aria-pressed") != "true":
            chip.click()
            page.wait_for_timeout(100)
        self.expect(chip).to_have_attribute("aria-pressed", "true")

    def login(self, page, user):
        page.locator("[name=username]").fill(user.username)
        page.locator("[name=password]").fill("test-password")
        page.locator("#login button").click()
        self.expect(page.locator(".metrics")).to_be_visible()

    def install_mic_hooks(self, page, reject_if_closed=False):
        page.evaluate(
            """rejectIfClosed => {
              window.__micTracks = [];
              window.__contexts = [];
              window.__gumCalls = 0;
              window.__delayNextResume = false;
              window.__resolveDelayedResume = null;
              const origGetUserMedia = navigator.mediaDevices.getUserMedia.bind(
                navigator.mediaDevices
              );
              navigator.mediaDevices.getUserMedia = async (constraints) => {
                window.__gumCalls += 1;
                const stream = await origGetUserMedia(constraints);
                window.__micTracks.push(...stream.getAudioTracks());
                return stream;
              };
              const OrigAudioContext = window.AudioContext;
              const origResume = OrigAudioContext.prototype.resume;
              OrigAudioContext.prototype.resume = function (...args) {
                if (!window.__delayNextResume) return origResume.apply(this, args);
                window.__delayNextResume = false;
                return new Promise((resolve, reject) => {
                  window.__resolveDelayedResume = () => {
                    window.__resolveDelayedResume = null;
                    if (!rejectIfClosed && this.state === 'closed') {
                      resolve();
                      return;
                    }
                    origResume.apply(this, args).then(resolve, reject);
                  };
                });
              };
              window.AudioContext = class extends OrigAudioContext {
                constructor(...args) {
                  super(...args);
                  window.__contexts.push(this);
                }
              };
            }""",
            reject_if_closed,
        )

    def test_drafts_content_and_study_recording(self):
        self.open_browser()
        page = self.page(self.live_server_url, 390)
        self.expect(page.locator("#login button")).to_have_text("登录")
        page.locator("[name=username]").fill("teacher")
        self.switch(page, "en")
        self.expect(page.locator("[name=username]")).to_have_value("teacher")
        page.reload()
        self.expect(page.locator("#login button")).to_have_text("Sign in")
        page.locator("[name=username]").fill(self.admin.username)
        page.locator("[name=password]").fill("wrong password")
        page.locator("#login button").click()
        self.expect(page.locator("#notice")).to_have_text(
            "Incorrect username or password."
        )
        self.switch(page, "zh-CN")
        self.expect(page.locator("#notice")).to_have_text("用户名或密码错误。")
        self.switch(page, "en")
        self.login(page, self.admin)
        page.locator("nav [href='#admin']").click()
        form = page.locator("#import")
        form.locator("[name=format]").select_option("passage")
        form.locator("textarea").fill("朝辞白帝彩云间\nLine two")
        self.switch(page, "zh-CN")
        self.expect(form.locator("textarea")).to_have_value("朝辞白帝彩云间\nLine two")
        self.expect(form.locator("[name=collection] option:checked")).to_have_text(
            "Library"
        )
        form.locator("[name=format]").select_option("csv")
        form.locator("[type=file]").set_input_files(
            {
                "name": "Ready.csv",
                "mimeType": "text/csv",
                "buffer": b"type,text\nknowledge,Ready",
            }
        )
        self.switch(page, "en")
        self.assertEqual(
            form.locator("[type=file]").evaluate("el => el.files[0].name"), "Ready.csv"
        )
        self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), 390)

        page.locator("nav [href='#library']").click()
        self.expect(page.locator(".entry .source")).to_have_text("Ready")
        self.switch(page, "zh-CN")
        self.expect(page.locator(".entry h3")).to_have_text("Sign in")
        self.expect(page.locator(".entry .source")).to_have_text("Ready")
        self.expect(page.locator(".entry .tag")).not_to_have_text("Ready")

        page.locator("nav [href='#study']").click()
        page.locator("#setup button.accent").click()
        self.expect(page.locator("#main .row-between strong")).to_have_text("Library")
        self.expect(page.locator(".study-card .eyebrow")).to_contain_text("知识点")
        self.expect(page.locator(".study-card")).not_to_contain_text("Sign in")
        self.expect(page.locator("#cancel-recording")).to_be_hidden()
        page.locator("#speak").click()
        self.expect(page.locator("#record-state")).to_have_text("正在录音…")
        self.expect(page.locator("#cancel-recording")).to_be_visible()
        self.expect(page.locator("#cancel-recording")).to_have_text("取消录音")
        self.expect(page.locator("#forgot")).to_be_hidden()
        self.expect(page.locator("#skip")).to_be_hidden()
        self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), 390)
        self.switch(page, "en")
        self.expect(page.locator(".study-card .eyebrow")).to_contain_text("Knowledge")
        self.expect(page.locator(".study-card")).not_to_contain_text("Sign in")
        self.expect(page.locator("#speak")).to_have_text("Stop & submit")
        self.expect(page.locator("#cancel-recording")).to_have_text("Cancel recording")
        self.expect(page.locator("#forgot")).to_be_hidden()
        self.expect(page.locator("#skip")).to_be_hidden()
        with patch(
            "arena.ai.judge_audio",
            return_value=(["complete"], {"voice_model": "test", "kind": "knowledge", "judge_mode": "semantic_cloze"}),
        ) as judge:
            study_requests = []
            page.on(
                "request",
                lambda req: study_requests.append(req.url)
                if "/api/study/act" in req.url
                else None,
            )
            page.locator("#cancel-recording").click()
            self.expect(page.locator("#speak")).to_have_text("Speak")
            self.expect(page.locator("#cancel-recording")).to_be_hidden()
            self.expect(page.locator("#forgot")).to_be_visible()
            self.expect(page.locator("#forgot")).to_be_enabled()
            self.expect(page.locator("#skip")).to_be_visible()
            self.expect(page.locator("#skip")).to_be_enabled()
            self.expect(page.locator("#record-state")).to_have_text("")
            self.assertEqual(study_requests, [])
            judge.assert_not_called()
            self.switch(page, "zh-CN")
            self.expect(page.locator(".study-card .eyebrow")).to_contain_text("知识点")
            self.expect(page.locator(".study-card")).not_to_contain_text("Sign in")
            self.expect(page.locator("#speak")).to_have_text("语音作答")
            self.switch(page, "en")
            page.locator("#speak").click()
            self.expect(page.locator("#speak")).to_have_text("Stop & submit")
            self.expect(page.locator("#record-state")).to_have_text(
                "Recording your answer…"
            )
            page.locator("#speak").click()
            self.expect(page.locator(".answers")).to_be_visible()
            self.assertEqual(len(study_requests), 1)
            judge.assert_called_once()
        self.switch(page, "zh-CN")
        self.expect(page.locator(".study-card .eyebrow")).to_contain_text(
            "知识点 · Sign in"
        )
        self.expect(page.locator(".study-card .badge")).to_contain_text("回忆")
        self.expect(page.locator(".answers h3").first).to_have_text("答案")
        self.expect(page.locator(".answers li")).to_contain_text("Ready")
        self.expect(page.locator(".answers .source")).to_have_text("Sign in")
        self.switch(page, "en")
        self.expect(page.locator(".study-card .eyebrow")).to_contain_text(
            "Knowledge · Sign in"
        )

    def test_study_front_hides_title_and_back_reveals_for_knowledge_and_passage(self):
        self.item.title = "Unique Knowledge Title"
        self.item.save(update_fields=["title"])
        poetry = Collection.objects.create(name="Poetry")
        poem = Item.objects.create(
            collection=poetry,
            kind="passage",
            title="早发白帝城",
            text="两岸猿声啼不住，\n轻舟已过万重山。",
        )
        Card.objects.create(
            target=ensure_default_target(poem),
            content={
                "prompt": "两岸猿声啼不住，\n___。",
                "answers": ["轻舟已过万重山"],
                "explanation": "诗句节选。",
            },
        )
        untitled = Item.objects.create(
            collection=self.collection,
            kind="knowledge",
            title="",
            text="No title source",
        )
        Card.objects.create(
            target=ensure_default_target(untitled),
            content={
                "prompt": "Untitled ___ prompt.",
                "answers": ["answer"],
                "explanation": "Plain explanation.",
            },
        )

        self.open_browser()
        page = self.page(self.live_server_url, 390)
        self.login(page, self.student)
        page.locator("nav [href='#study']").click()
        page.locator("#setup button.accent").click()

        cases_by_snippet = {
            "Say": ("Library", "知识点", "Knowledge", "Unique Knowledge Title"),
            "两岸猿声": ("Poetry", "诗词／节选", "Passage", "早发白帝城"),
            "Untitled": ("Library", "知识点", "Knowledge", ""),
        }

        # Verify skip advances directly to the next card front with title hidden.
        self.expect(page.locator(".meta")).to_have_text("第 1 张，共 3 张")
        page.locator("#skip").click()
        self.expect(page.locator(".meta")).to_have_text("第 2 张，共 3 张")
        skipped_q = page.locator(".study-card .question").inner_text()
        _, zh_kind, _, title = cases_by_snippet[
            next(k for k in cases_by_snippet if k in skipped_q)
        ]
        self.expect(page.locator(".study-card .eyebrow")).to_contain_text(zh_kind)
        if title:
            self.expect(page.locator(".study-card")).not_to_contain_text(title)

        # Start a fresh session and verify every card hides title on front and reveals it on back.
        page.locator("nav [href='#study']").click()
        page.locator("#setup button.accent").click()
        seen = set()
        for idx in range(3):
            self.expect(page.locator(".meta")).to_have_text(f"第 {idx + 1} 张，共 3 张")
            question_text = page.locator(".study-card .question").inner_text()
            matched_key = next(k for k in cases_by_snippet if k in question_text)
            seen.add(matched_key)
            collection, zh_kind, en_kind, title = cases_by_snippet[matched_key]

            self.expect(page.locator("#main .row-between strong")).to_have_text(
                collection
            )
            self.expect(page.locator(".study-card .eyebrow")).to_contain_text(zh_kind)
            self.expect(page.locator(".study-card")).not_to_contain_text(
                "Unique Knowledge Title"
            )
            self.expect(page.locator(".study-card")).not_to_contain_text("早发白帝城")
            self.switch(page, "en")
            self.expect(page.locator(".study-card .eyebrow")).to_contain_text(en_kind)
            page.reload()
            self.expect(page.locator(".study-card .eyebrow")).to_contain_text(en_kind)
            if title:
                self.expect(page.locator(".study-card")).not_to_contain_text(title)

            page.locator("#forgot").click()
            self.expect(page.locator(".answers")).to_be_visible()
            if en_kind == "Passage":
                expected_en_back = f"{en_kind} · Recitation · {title}"
                expected_zh_back = f"{zh_kind} · 原文默写 · {title}"
            else:
                expected_en_back = f"{en_kind} · {title}" if title else en_kind
                expected_zh_back = f"{zh_kind} · {title}" if title else zh_kind
            self.expect(page.locator(".study-card .eyebrow")).to_contain_text(
                expected_en_back
            )
            page.reload()
            self.expect(page.locator(".study-card .eyebrow")).to_contain_text(
                expected_en_back
            )
            self.switch(page, "zh-CN")
            self.expect(page.locator(".study-card .eyebrow")).to_contain_text(
                expected_zh_back
            )

            page.locator("#next").click()
        self.expect(page.locator("#main h1")).to_have_text("本轮已结束")
        self.assertEqual(seen, set(cases_by_snippet))

    def test_study_count_draft_switches_validation_and_session_size(self):
        for i in range(4):
            item = Item.objects.create(
                collection=self.collection,
                kind="knowledge",
                title=f"Extra {i}",
                text=f"Ready {i}",
            )
            Card.objects.create(
                target=ensure_default_target(item), content={**self.content, "prompt": f"Say {i} ___ aloud."}
            )
        self.open_browser()
        page = self.page(self.live_server_url, 390)
        self.login(page, self.student)
        page.locator("nav [href='#study']").click()
        count = page.locator("#setup [name=count]")
        self.expect(count).to_have_value("20")
        count.fill("3")
        self.switch(page, "zh-CN")
        self.expect(page.locator(".panel > p.muted")).to_have_text(
            "优先复习到期条目，不足部分从新条目随机补足，并打乱本轮顺序。"
        )
        self.expect(count).to_have_value("3")
        self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), 390)
        self.switch(page, "en")
        self.expect(count).to_have_value("3")
        self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), 390)
        count.fill("101")
        page.locator("#setup button.accent").click()
        self.expect(page.locator("#notice")).to_have_text(
            "Enter a number no greater than 100."
        )
        count.fill("3")
        self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), 390)
        page.locator("#setup button.accent").click()
        self.expect(page.locator(".meta")).to_have_text("Card 1 / 3")
        self.switch(page, "zh-CN")
        self.expect(page.locator(".meta")).to_have_text("第 1 张，共 3 张")

    def test_study_grading_failure_restores_skip_after_recording(self):
        self.open_browser()
        page = self.page(self.live_server_url, 390)
        self.login(page, self.student)
        page.locator("nav [href='#study']").click()
        page.locator("#setup button.accent").click()
        page.locator("#speak").click()
        self.expect(page.locator("#cancel-recording")).to_be_visible()
        with patch("arena.ai.judge_audio", side_effect=ai.ModelError("unavailable")):
            page.locator("#speak").click()
            self.expect(page.locator("#speak")).to_have_text("重新判题")
        self.expect(page.locator("#cancel-recording")).to_be_hidden()
        self.expect(page.locator("#forgot")).to_be_visible()
        self.expect(page.locator("#forgot")).to_be_enabled()
        self.expect(page.locator("#skip")).to_be_visible()
        self.expect(page.locator("#skip")).to_be_enabled()

    def test_duel_generation_progress_updates_and_survives_reload(self):
        # Issue #36: newly accepted duels enter ready immediately with zero
        # generation jobs; a legacy pre-#36 generating room with no ready
        # questions settles cleanly as cancelled in both languages.
        items = [self.item]
        for i in range(4):
            item = Item.objects.create(
                collection=self.collection, kind="knowledge", text=f"Extra {i}"
            )
            Card.objects.create(target=ensure_default_target(item), content=self.content)
            items.append(item)
        legacy_duel = Duel.objects.create(
            a=self.admin,
            b=self.student,
            scope=[self.collection.pk],
            size=5,
            mode="invite",
            state="generating",
        )
        for number, item in enumerate(items, 1):
            Round.objects.create(
                duel=legacy_duel, number=number, target=ensure_default_target(item)
            )
        self.open_browser()
        page = self.page(self.live_server_url, 320)
        self.login(page, self.student)
        page.evaluate("id => location.hash = 'room/' + id", legacy_duel.pk)
        self.expect(page.locator("h2")).to_have_text("对战已关闭")
        self.expect(page.get_by_role("progressbar")).to_have_count(0)
        self.switch(page, "en")
        self.expect(page.locator("h2")).to_have_text("Match closed")
        self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), 320)

        # Instant invite acceptance lands straight in ready with #ready visible.
        writer = ThreadPoolExecutor(max_workers=1)
        self.addCleanup(writer.shutdown)
        duel_pk = writer.submit(
            lambda: Duel.objects.create(
                a=self.admin,
                b=self.student,
                scope=[self.collection.pk],
                size=5,
                mode="invite",
                state="invited",
            ).pk
        ).result()
        page.evaluate("id => location.hash = 'room/' + id", duel_pk)
        self.expect(page.locator("#accept")).to_be_visible()
        page.locator("#accept").click()
        self.expect(page.locator("#ready")).to_be_visible()
        self.expect(page.get_by_role("progressbar")).to_have_count(0)
        self.assertEqual(writer.submit(lambda: Job.objects.count()).result(), 0)
        self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), 320)

    def test_each_player_can_switch_during_a_duel(self):
        duel = Duel.objects.create(
            a=self.admin,
            b=self.student,
            scope=[self.collection.pk],
            size=1,
            mode="invite",
            state="ready",
        )
        Round.objects.create(duel=duel, number=1, target=ensure_default_target(self.item), content=self.content)
        self.open_browser()
        first = self.page(self.live_server_url, 1280)
        self.login(first, self.admin)
        self.switch(first, "en")
        second = self.page(self.live_server_url.replace("localhost", "127.0.0.1"), 320)
        self.login(second, self.student)
        # The independent host and browser have no guest cookie for the teacher.
        remote = self.page(self.live_server_url.replace("localhost", "127.0.0.1"), 390)
        self.login(remote, self.admin)
        self.expect(remote.locator("html")).to_have_attribute("lang", "en")

        for page in (first, second):
            page.evaluate("id => location.hash = 'room/' + id", duel.pk)
            page.locator("#ready").click()
        self.expect(second.locator("#speak")).to_have_text("语音作答")
        self.expect(first.locator(".study-card > p").first).to_have_text("Library")
        self.expect(second.locator(".study-card > p").first).to_have_text("Library")
        self.expect(first.locator(".study-card")).not_to_contain_text("Sign in")
        self.expect(second.locator(".study-card")).not_to_contain_text("Sign in")
        self.assertLessEqual(
            second.evaluate("document.documentElement.scrollWidth"), 320
        )
        endpoint = self.live_server_url + f"/api/arena/{duel.pk}"
        room = first.request.get(endpoint).json()
        deadline = room["deadline"]
        self.assertEqual(room["collection"], "Library")
        self.assertNotIn("title", room)
        first.locator("#speak").click()
        self.expect(first.locator("#finish")).to_have_text("Stop & submit")
        self.expect(first.locator("#cancel-recording")).to_have_text("Cancel recording")
        self.switch(first, "zh-CN")
        self.expect(first.locator("#finish")).to_have_text("结束并提交")
        self.expect(first.locator("#cancel-recording")).to_have_text("取消录音")
        self.expect(first.locator("#clock")).to_contain_text("秒")
        self.expect(first.locator(".study-card > p").first).to_have_text("Library")
        self.switch(second, "en")
        self.expect(second.locator("#speak")).to_have_text("Speak")
        self.expect(second.locator(".study-card > p").first).to_have_text("Library")
        self.assertEqual(
            first.locator(".question").inner_text(),
            second.locator(".question").inner_text(),
        )
        second.locator("#speak").click()
        self.expect(second.locator("#finish")).to_have_text("Stop & submit")
        self.expect(second.locator("#cancel-recording")).to_have_text(
            "Cancel recording"
        )
        self.assertLessEqual(
            second.evaluate("document.documentElement.scrollWidth"), 320
        )
        writer = ThreadPoolExecutor(max_workers=1)
        self.addCleanup(writer.shutdown)
        with patch(
            "arena.ai.judge_audio",
            return_value=(["complete"], {"voice_model": "test", "kind": "knowledge", "judge_mode": "semantic_cloze"}),
        ) as judge:
            duel_posts = []
            for p in (first, second):
                p.on(
                    "request",
                    lambda req: duel_posts.append(req.url)
                    if req.method == "POST" and "/api/arena/" in req.url
                    else None,
                )
            first.locator("#cancel-recording").click()
            second.locator("#cancel-recording").click()
            self.expect(first.locator("#speak")).to_have_text("语音作答")
            self.expect(second.locator("#speak")).to_have_text("Speak")
            self.expect(first.locator("#clock")).to_be_visible()
            self.expect(second.locator("#clock")).to_be_visible()
            seconds_after_cancel = int(
                re.search(r"\d+", first.locator("#clock").inner_text()).group()
            )
            first.wait_for_function(
                """prev => {
                  const m = document.querySelector('#clock')?.textContent.match(/\\d+/);
                  return m && Number(m[0]) < prev;
                }""",
                arg=seconds_after_cancel,
            )
            self.assertEqual(duel_posts, [])
            self.assertEqual(writer.submit(Submission.objects.count).result(), 0)
            judge.assert_not_called()
            room = first.request.get(endpoint).json()
            self.assertEqual(room["deadline"], deadline)
            self.assertIsNone(room["submission"])
            first.locator("#speak").click()
            self.expect(first.locator("#finish")).to_have_text("结束并提交")
            first.locator("#finish").click()
            self.expect(first.locator(".answers")).to_be_visible()
            judge.assert_called_once()
        self.expect(first.locator(".study-card h2")).to_have_text("你拿下了这一分")
        self.expect(second.locator(".study-card h2")).to_have_text(
            "Home won this point"
        )
        self.assertEqual(
            writer.submit(Submission.objects.filter(round__duel=duel).count).result(), 1
        )
        final_room = first.request.get(endpoint).json()
        self.assertEqual(final_room["outcome"], "point")
        self.assertEqual(final_room["point"], self.admin.pk)
        self.assertEqual(final_room["score_a"], 1)
        self.assertEqual(final_room["score_b"], 0)
        self.expect(first.locator(".answers .source")).to_have_text("Sign in")
        self.expect(second.locator(".answers h3").first).to_have_text("Answers")

    def test_study_stale_start_does_not_stop_next_card_recording(self):
        second_item = Item.objects.create(
            collection=self.collection, kind="knowledge", title="Second", text="Two"
        )
        Card.objects.create(
            target=ensure_default_target(second_item),
            content={"prompt": "Next ___ card.", "answers": ["Two"], "explanation": "Two"},
        )
        self.open_browser()
        page = self.page(self.live_server_url, 390)
        self.login(page, self.student)
        self.install_mic_hooks(page, reject_if_closed=False)
        page.locator("nav [href='#study']").click()
        page.locator("#setup button.accent").click()
        self.expect(page.locator(".study-card .question")).to_be_visible()
        first_word = page.locator(".study-card .question").inner_text().split()[0]

        page.evaluate("() => { window.__delayNextResume = true; }")
        page.locator("#speak").click()
        page.wait_for_function("() => Boolean(window.__resolveDelayedResume)")
        page.locator("#skip").click()
        self.expect(page.locator(".study-card .question")).not_to_contain_text(first_word)

        page.locator("#speak").click()
        self.expect(page.locator("#speak")).to_have_text("结束并提交")
        self.expect(page.locator("#cancel-recording")).to_be_visible()
        self.assertEqual(
            page.evaluate("() => window.__micTracks.at(-1).readyState"), "live"
        )

        page.evaluate("() => window.__resolveDelayedResume()")
        page.evaluate("() => new Promise(r => setTimeout(r, 60))")
        self.expect(page.locator("#speak")).to_have_text("结束并提交")
        self.expect(page.locator("#cancel-recording")).to_be_visible()
        self.expect(page.locator("#record-state")).to_have_text("正在录音…")
        self.expect(page.locator("#notice")).to_be_hidden()
        self.assertEqual(
            page.evaluate("() => window.__micTracks.at(-1).readyState"), "live"
        )

        with patch(
            "arena.ai.judge_audio",
            return_value=(["complete"], {"voice_model": "test", "kind": "knowledge", "judge_mode": "semantic_cloze"}),
        ) as judge:
            page.locator("#speak").click()
            self.expect(page.locator(".answers")).to_be_visible()
            judge.assert_called_once()

    def test_duel_stale_start_does_not_stop_next_round_recording(self):
        second_item = Item.objects.create(
            collection=self.collection, kind="knowledge", title="Second", text="Two"
        )
        second_content = {
            "prompt": "Next ___ round.",
            "answers": ["Two"],
            "explanation": "Two",
        }
        duel = Duel.objects.create(
            a=self.admin,
            b=self.student,
            scope=[self.collection.pk],
            size=2,
            mode="invite",
            state="playing",
            ready_a=True,
            ready_b=True,
            clock=timezone.now() - timedelta(seconds=1),
        )
        r1 = Round.objects.create(
            duel=duel, number=1, target=ensure_default_target(self.item), content=self.content
        )
        Round.objects.create(
            duel=duel, number=2, target=ensure_default_target(second_item), content=second_content
        )
        writer = ThreadPoolExecutor(max_workers=1)
        self.addCleanup(writer.shutdown)
        self.open_browser()
        first = self.page(self.live_server_url, 1280)
        self.login(first, self.admin)
        self.install_mic_hooks(first, reject_if_closed=True)
        first.evaluate("id => location.hash = 'room/' + id", duel.pk)
        self.expect(first.locator("#speak")).to_have_text("语音作答")

        # Cancel once in round 1, then start a delayed restart before round 2 begins.
        first.locator("#speak").click()
        self.expect(first.locator("#cancel-recording")).to_be_visible()
        first.locator("#cancel-recording").click()
        self.expect(first.locator("#speak")).to_have_text("语音作答")

        first.evaluate("() => { window.__delayNextResume = true; }")
        first.locator("#speak").click()
        first.wait_for_function("() => Boolean(window.__resolveDelayedResume)")

        def advance_to_reveal():
            Round.objects.filter(pk=r1.pk).update(outcome="no_point")
            Duel.objects.filter(pk=duel.pk).update(
                state="reveal", clock=timezone.now() + timedelta(seconds=6)
            )

        writer.submit(advance_to_reveal).result()
        self.expect(first.locator(".answers")).to_be_visible()

        writer.submit(
            Duel.objects.filter(pk=duel.pk).update,
            state="playing",
            number=2,
            clock=timezone.now() - timedelta(seconds=1),
        ).result()
        self.expect(first.locator(".study-card .eyebrow")).to_contain_text(
            "第 2 题，共 2 题"
        )
        self.expect(first.locator(".study-card .question")).to_contain_text("Next")
        self.expect(first.locator("#speak")).to_have_text("语音作答")

        first.locator("#speak").click()
        self.expect(first.locator("#finish")).to_have_text("结束并提交")
        self.expect(first.locator("#cancel-recording")).to_be_visible()
        self.assertEqual(
            first.evaluate("() => window.__micTracks.at(-1).readyState"), "live"
        )

        first.evaluate("() => window.__resolveDelayedResume()")
        first.evaluate("() => new Promise(r => setTimeout(r, 60))")
        self.expect(first.locator("#finish")).to_have_text("结束并提交")
        self.expect(first.locator("#cancel-recording")).to_be_visible()
        self.expect(first.locator("#notice")).to_be_hidden()
        self.assertEqual(
            first.evaluate("() => window.__micTracks.at(-1).readyState"), "live"
        )

        with patch(
            "arena.ai.judge_audio",
            return_value=(["complete"], {"voice_model": "test", "kind": "knowledge", "judge_mode": "semantic_cloze"}),
        ) as judge:
            first.locator("#finish").click()
            self.expect(first.locator(".answers")).to_be_visible()
            judge.assert_called_once()
        self.assertEqual(
            writer.submit(Submission.objects.filter(round__duel=duel).count).result(), 1
        )
        room = first.request.get(
            self.live_server_url + f"/api/arena/{duel.pk}"
        ).json()
        self.assertEqual(room["outcome"], "point")
        self.assertEqual(room["point"], self.admin.pk)

    def test_study_held_skip_keeps_speak_disabled_after_stale_start(self):
        second_item = Item.objects.create(
            collection=self.collection, kind="knowledge", title="Second", text="Two"
        )
        Card.objects.create(
            target=ensure_default_target(second_item),
            content={"prompt": "Next ___ card.", "answers": ["Two"], "explanation": "Two"},
        )
        self.open_browser()
        page = self.page(self.live_server_url, 390)
        self.login(page, self.student)
        self.install_mic_hooks(page, reject_if_closed=False)
        page.locator("nav [href='#study']").click()
        page.locator("#setup button.accent").click()
        self.expect(page.locator(".study-card .question")).to_be_visible()
        first_word = page.locator(".study-card .question").inner_text().split()[0]

        page.evaluate("() => { window.__delayNextResume = true; }")
        page.locator("#speak").click()
        page.wait_for_function("() => Boolean(window.__resolveDelayedResume)")

        held_skips = []

        def intercept_study_act(route):
            ctype = route.request.headers.get("content-type") or ""
            payload = (
                json.loads(route.request.post_data or "{}")
                if "application/json" in ctype
                else {}
            )
            if payload.get("action") == "skip":
                held_skips.append(route)
            else:
                route.continue_()

        self.addCleanup(lambda: [r.abort() for r in held_skips])
        page.route("**/api/study/act", intercept_study_act)
        with page.expect_request("**/api/study/act"):
            page.locator("#skip").click()
        # Bounded wait that keeps dispatching Playwright events so the route
        # handler can receive and hold the skip.
        page.wait_for_timeout(100)
        self.assertEqual(len(held_skips), 1)
        self.expect(page.locator("#speak")).to_be_disabled()

        # Settling the stale Speak start while Skip is in flight must not re-enable Speak.
        page.evaluate(
            """() => {
              const btn = document.querySelector('#speak');
              window.__speakEnabledDuringSkip = !btn.disabled;
              window.__speakObs = new MutationObserver(() => {
                if (!btn.disabled) window.__speakEnabledDuringSkip = true;
              });
              window.__speakObs.observe(btn, { attributes: true, attributeFilter: ['disabled'] });
            }"""
        )
        gum_calls = page.evaluate("() => window.__gumCalls")
        page.evaluate("() => window.__resolveDelayedResume()")
        page.wait_for_function("() => !document.querySelector('#speak').dataset.busy")
        page.evaluate("() => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)))")
        self.assertFalse(page.evaluate("() => { window.__speakObs.disconnect(); return window.__speakEnabledDuringSkip; }"))
        self.expect(page.locator("#speak")).to_be_disabled()
        page.evaluate(
            "() => document.querySelector('#speak').dispatchEvent(new MouseEvent('click', { bubbles: true, cancelable: true }))"
        )
        page.wait_for_function("() => !document.querySelector('#speak').dataset.busy")
        self.assertEqual(page.evaluate("() => window.__gumCalls"), gum_calls)
        self.expect(page.locator("#speak")).to_be_disabled()
        self.expect(page.locator(".study-card .question")).to_contain_text(first_word)

        route = held_skips.pop()
        route.continue_()
        page.unroute("**/api/study/act", intercept_study_act)
        self.expect(page.locator(".study-card .question")).not_to_contain_text(first_word)
        self.expect(page.locator("#speak")).to_be_enabled()

        page.locator("#speak").click()
        self.expect(page.locator("#speak")).to_have_text("结束并提交")
        with patch(
            "arena.ai.judge_audio",
            return_value=(["complete"], {"voice_model": "test", "kind": "knowledge", "judge_mode": "semantic_cloze"}),
        ) as judge:
            page.locator("#speak").click()
            self.expect(page.locator(".answers")).to_be_visible()
            judge.assert_called_once()

    def test_duel_stale_start_at_zero_keeps_speak_disabled_and_mic_closed(self):
        duel = Duel.objects.create(
            a=self.admin,
            b=self.student,
            scope=[self.collection.pk],
            size=1,
            mode="invite",
            state="playing",
            ready_a=True,
            ready_b=True,
            clock=timezone.now() - timedelta(seconds=5),
        )
        r1 = Round.objects.create(
            duel=duel, number=1, target=ensure_default_target(self.item), content=self.content
        )
        Submission.objects.create(
            round=r1,
            user=self.student,
            status="grading",
            expires=timezone.now() + timedelta(minutes=4),
        )
        writer = ThreadPoolExecutor(max_workers=1)
        self.addCleanup(writer.shutdown)
        self.open_browser()
        first = self.page(self.live_server_url, 1280)
        self.login(first, self.admin)
        self.install_mic_hooks(first, reject_if_closed=False)
        first.evaluate("id => location.hash = 'room/' + id", duel.pk)
        self.expect(first.locator("#speak")).to_have_text("语音作答")

        first.evaluate(
            """() => {
              window.__delayNextResume = true;
              window.__oldSpeakBtn = document.querySelector('#speak');
            }"""
        )
        first.locator("#speak").click()
        first.wait_for_function("() => Boolean(window.__resolveDelayedResume)")
        gum_calls = first.evaluate("() => window.__gumCalls")

        writer.submit(
            Duel.objects.filter(pk=duel.pk).update,
            clock=timezone.now() - timedelta(seconds=31),
        ).result()
        self.expect(first.locator("#clock")).to_have_text("0 秒")
        self.expect(first.locator("#speak")).to_be_disabled()
        self.assertEqual(
            first.evaluate("() => window.__micTracks.at(-1).readyState"), "ended"
        )

        # Settling the stale Speak start at 0s must never transiently re-enable Speak or open the mic.
        first.evaluate(
            """() => {
              window.__speakEnabledAtZero = !window.__oldSpeakBtn.disabled || Boolean(document.querySelector('#speak') && !document.querySelector('#speak').disabled);
              const check = () => {
                const current = document.querySelector('#speak');
                if (!window.__oldSpeakBtn.disabled || (current && !current.disabled)) {
                  window.__speakEnabledAtZero = true;
                }
              };
              window.__zeroBtnObs = new MutationObserver(check);
              window.__zeroBtnObs.observe(window.__oldSpeakBtn, { attributes: true, attributeFilter: ['disabled'] });
              window.__zeroMainObs = new MutationObserver(check);
              window.__zeroMainObs.observe(document.querySelector('#main'), {
                subtree: true,
                childList: true,
                attributes: true,
                attributeFilter: ['disabled']
              });
            }"""
        )
        first.evaluate("() => window.__resolveDelayedResume()")
        first.wait_for_function("() => !window.__oldSpeakBtn.dataset.busy")
        first.evaluate("() => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)))")
        self.assertFalse(
            first.evaluate(
                """() => {
                  window.__zeroBtnObs.disconnect();
                  window.__zeroMainObs.disconnect();
                  return window.__speakEnabledAtZero;
                }"""
            )
        )
        self.expect(first.locator("#speak")).to_be_disabled()
        self.assertEqual(first.evaluate("() => window.__gumCalls"), gum_calls)
        first.evaluate(
            "() => document.querySelector('#speak').dispatchEvent(new MouseEvent('click', { bubbles: true, cancelable: true }))"
        )
        first.wait_for_function("() => !document.querySelector('#speak')?.dataset.busy")
        self.expect(first.locator("#speak")).to_be_disabled()
        self.assertEqual(first.evaluate("() => window.__gumCalls"), gum_calls)
        self.expect(first.locator("#notice")).to_be_hidden()

    def test_duel_same_round_redraw_keeps_speak_locked_and_cancel_stays_idle(self):
        duel = Duel.objects.create(
            a=self.admin,
            b=self.student,
            scope=[self.collection.pk],
            size=1,
            mode="invite",
            state="playing",
            ready_a=True,
            ready_b=True,
            clock=timezone.now() - timedelta(seconds=1),
        )
        Round.objects.create(
            duel=duel, number=1, target=ensure_default_target(self.item), content=self.content
        )
        writer = ThreadPoolExecutor(max_workers=1)
        self.addCleanup(writer.shutdown)
        self.open_browser()
        first = self.page(self.live_server_url, 1280)
        self.login(first, self.admin)
        self.install_mic_hooks(first, reject_if_closed=False)
        first.evaluate("id => location.hash = 'room/' + id", duel.pk)
        self.expect(first.locator("#speak")).to_have_text("语音作答")

        first.evaluate(
            """() => {
              window.__delayNextResume = true;
              window.__oldSpeakBtn = document.querySelector('#speak');
            }"""
        )
        first.locator("#speak").click()
        first.wait_for_function("() => Boolean(window.__resolveDelayedResume)")
        gum_calls = first.evaluate("() => window.__gumCalls")
        self.expect(first.locator("#speak")).to_be_disabled()

        # Same-round redraw via collection rename must keep Speak locked.
        writer.submit(
            Collection.objects.filter(pk=self.collection.pk).update,
            name="Renamed Library",
        ).result()
        self.expect(first.locator(".study-card > p").first).to_have_text(
            "Renamed Library"
        )
        self.expect(first.locator("#speak")).to_be_disabled()
        first.evaluate(
            "() => document.querySelector('#speak').dispatchEvent(new MouseEvent('click', { bubbles: true, cancelable: true }))"
        )
        self.assertEqual(first.evaluate("() => window.__gumCalls"), gum_calls)

        first.evaluate("() => window.__resolveDelayedResume()")
        first.wait_for_function("() => !window.__oldSpeakBtn.dataset.busy")
        self.expect(first.locator("#finish")).to_have_text("结束并提交")
        self.expect(first.locator("#cancel-recording")).to_be_visible()

        first.locator("#cancel-recording").click()
        self.expect(first.locator("#speak")).to_have_text("语音作答")
        self.expect(first.locator("#speak")).to_be_enabled()
        self.expect(first.locator("#cancel-recording")).to_have_count(0)
        first.evaluate(
            "() => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)))"
        )
        self.expect(first.locator("#speak")).to_have_text("语音作答")
        self.expect(first.locator("#cancel-recording")).to_have_count(0)

        with patch(
            "arena.ai.judge_audio",
            return_value=(["complete"], {"voice_model": "test", "kind": "knowledge", "judge_mode": "semantic_cloze"}),
        ) as judge:
            first.locator("#speak").click()
            self.expect(first.locator("#finish")).to_have_text("结束并提交")
            first.locator("#finish").click()
            self.expect(first.locator(".answers")).to_be_visible()
            judge.assert_called_once()
        self.assertEqual(
            writer.submit(Submission.objects.filter(round__duel=duel).count).result(), 1
        )
        room = first.request.get(
            self.live_server_url + f"/api/arena/{duel.pk}"
        ).json()
        self.assertEqual(room["outcome"], "point")
        self.assertEqual(room["point"], self.admin.pk)

    def test_duel_cutoff_at_speak_entry_releases_cleanly_without_leak(self):
        duel = Duel.objects.create(
            a=self.admin,
            b=self.student,
            scope=[self.collection.pk],
            size=1,
            mode="invite",
            state="playing",
            ready_a=True,
            ready_b=True,
            clock=timezone.now() - timedelta(seconds=10),
        )
        r1 = Round.objects.create(
            duel=duel, number=1, target=ensure_default_target(self.item), content=self.content
        )
        Submission.objects.create(
            round=r1,
            user=self.student,
            status="grading",
            expires=timezone.now() + timedelta(minutes=4),
        )
        writer = ThreadPoolExecutor(max_workers=1)
        self.addCleanup(writer.shutdown)
        self.open_browser()

        # Case 1: Entry sees milliseconds left and clock expires right after entry; no context may stay running.
        first = self.page(self.live_server_url, 1280)
        self.login(first, self.admin)
        self.install_mic_hooks(first, reject_if_closed=False)
        first.evaluate("id => location.hash = 'room/' + id", duel.pk)
        self.expect(first.locator("#speak")).to_have_text("语音作答")
        deadline_iso = first.request.get(
            self.live_server_url + f"/api/arena/{duel.pk}"
        ).json()["deadline"]

        first.evaluate(
            """deadlineIso => {
              const target = Date.parse(deadlineIso);
              let entry = true;
              Date.now = () => {
                if (entry) {
                  entry = false;
                  return target - 50;
                }
                return target + 500;
              };
              const btn = document.querySelector('#speak');
              window.__oldSpeakBtn = btn;
              btn.dispatchEvent(new MouseEvent('click', { bubbles: true, cancelable: true }));
            }""",
            deadline_iso,
        )
        first.wait_for_function("() => !window.__oldSpeakBtn.dataset.busy")
        self.expect(first.locator("#clock")).to_have_text("0 秒")
        self.expect(first.locator("#speak")).to_be_disabled()
        first.evaluate(
            "() => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)))"
        )
        self.assertTrue(
            first.evaluate(
                "() => window.__contexts.every(ctx => ctx.state === 'closed')"
            )
        )
        self.assertTrue(
            first.evaluate(
                "() => window.__micTracks.every(track => track.readyState === 'ended')"
            )
        )
        self.assertEqual(
            writer.submit(
                Submission.objects.filter(round=r1, user=self.admin).count
            ).result(),
            0,
        )

        # Case 2: Clock is already past deadline at Speak entry before tick runs; no mic or context opens.
        second_view = self.page(self.live_server_url, 1280)
        self.login(second_view, self.admin)
        self.install_mic_hooks(second_view, reject_if_closed=False)
        second_view.evaluate("id => location.hash = 'room/' + id", duel.pk)
        self.expect(second_view.locator("#speak")).to_have_text("语音作答")
        second_view.evaluate(
            """deadlineIso => {
              const target = Date.parse(deadlineIso);
              Date.now = () => target + 500;
              const btn = document.querySelector('#speak');
              window.__oldSpeakBtn = btn;
              btn.dispatchEvent(new MouseEvent('click', { bubbles: true, cancelable: true }));
            }""",
            deadline_iso,
        )
        second_view.wait_for_function("() => !window.__oldSpeakBtn.dataset.busy")
        self.expect(second_view.locator("#speak")).to_be_disabled()
        self.assertEqual(second_view.evaluate("() => window.__gumCalls"), 0)
        self.assertEqual(second_view.evaluate("() => window.__contexts.length"), 0)

    def test_long_collection_name_wraps_on_narrow_duel_card(self):
        long_name = "FoundationsOfCellAndMolecularBiologyAndGenetics"
        self.collection.name = long_name
        self.collection.save(update_fields=["name"])
        duel = Duel.objects.create(
            a=self.admin,
            b=self.student,
            scope=[self.collection.pk],
            size=1,
            mode="invite",
            state="playing",
            ready_a=True,
            ready_b=True,
            clock=timezone.now() - timedelta(seconds=1),
        )
        Round.objects.create(duel=duel, number=1, target=ensure_default_target(self.item), content=self.content)
        self.open_browser()
        page = self.page(self.live_server_url, 320)
        self.login(page, self.student)
        page.evaluate("id => location.hash = 'room/' + id", duel.pk)
        label = page.locator(".study-card > p").first
        self.expect(label).to_have_text(long_name)
        self.expect(page.locator("#speak")).to_be_visible()
        self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), 320)
        self.assertTrue(label.evaluate("el => el.scrollWidth <= el.clientWidth"))
        card_box = page.locator(".study-card").bounding_box()
        label_box = label.bounding_box()
        self.assertIsNotNone(card_box)
        self.assertIsNotNone(label_box)
        self.assertLessEqual(card_box["width"], 320)
        self.assertLessEqual(
            label_box["x"] + label_box["width"], card_box["x"] + card_box["width"]
        )

    def test_duel_soft_partial_lobby_three_second_overtake_and_reveal_feedback(self):
        two_blank_content = {
            "prompt": "Say ___ and ___ aloud.",
            "answers": ["Ready", "Go"],
            "explanation": "Core meaning with minor details.",
        }
        Card.objects.filter(target__item=self.item).update(content=two_blank_content)
        self.open_browser()
        first = self.page(self.live_server_url, 1280)
        self.login(first, self.admin)
        second = self.page(self.live_server_url.replace("localhost", "127.0.0.1"), 320)
        self.login(second, self.student)

        # Verify updated lobby scoring copy in zh-CN and en on narrow 320px viewport.
        second.locator("nav [href='#arena']").click()
        self.expect(second.locator(".columns")).to_contain_text(
            "按计入罚时后的最早停录时间决出这一分：知识点与古诗文题半对加罚 3 秒，篇目背诵/归属题须全部答对才能得分。"
        )
        self.assertLessEqual(second.evaluate("document.documentElement.scrollWidth"), 320)
        self.switch(second, "en")
        self.expect(second.locator(".columns")).to_contain_text(
            "The earliest adjusted stop time wins the point: knowledge and classical answers allow a 3s partial penalty, while passages require a complete answer."
        )
        self.assertLessEqual(second.evaluate("document.documentElement.scrollWidth"), 320)
        self.switch(second, "zh-CN")

        writer = ThreadPoolExecutor(max_workers=1)
        self.addCleanup(writer.shutdown)

        # Duel 1: first player gets partial; round stays open inside 3s window so second overtakes.
        duel = writer.submit(
            lambda: Duel.objects.create(
                a=self.admin,
                b=self.student,
                scope=[self.collection.pk],
                size=1,
                mode="invite",
                state="playing",
                ready_a=True,
                ready_b=True,
                clock=timezone.now() - timedelta(seconds=1),
            )
        ).result()
        writer.submit(
            Round.objects.create,
            duel=duel,
            number=1,
            target=self.target,
            content=two_blank_content,
        ).result()
        for p in (first, second):
            self.install_mic_hooks(p)
            p.evaluate("id => location.hash = 'room/' + id", duel.pk)
            self.expect(p.locator("#speak")).to_be_visible()

        with patch(
            "arena.ai.judge_audio",
            return_value=(["complete", "partial"], {"voice_model": "test", "kind": "knowledge", "judge_mode": "semantic_cloze"}),
        ) as judge_a:
            first.locator("#speak").click()
            self.expect(first.locator("#finish")).to_be_visible()
            first.locator("#finish").click()
            self.expect(first.locator(".badge")).to_have_text("答案已收到，正在等待结果")
            judge_a.assert_called_once()

        # Opponent can still answer within the +3s window and overtake with a complete answer.
        self.expect(second.locator("#speak")).to_be_enabled()
        with patch(
            "arena.ai.judge_audio",
            return_value=(["complete", "complete"], {"voice_model": "test", "kind": "knowledge", "judge_mode": "semantic_cloze"}),
        ) as judge_b:
            second.locator("#speak").click()
            self.expect(second.locator("#finish")).to_be_visible()
            second.locator("#finish").click()
            self.expect(second.locator(".answers")).to_be_visible()
            judge_b.assert_called_once()

        # Both players see headings unchanged plus bilingual partial (+3s) penalty notes.
        self.expect(first.locator(".study-card h2")).to_have_text("Study 获得本题的分数")
        self.expect(first.locator(".study-card")).to_contain_text(
            "你的回答为半对（+3 秒罚时），对手拿下本题。"
        )
        self.switch(first, "en")
        self.expect(first.locator(".study-card")).to_contain_text(
            "Your answer was graded partial (+3s penalty); opponent won the point."
        )
        self.expect(second.locator(".study-card h2")).to_have_text("你拿下了这一分")
        self.expect(second.locator(".study-card")).to_contain_text(
            "对手回答为半对（+3 秒罚时），你凭借完整作答拿下本题。"
        )
        self.switch(second, "en")
        self.expect(second.locator(".study-card")).to_contain_text(
            "Opponent's answer was graded partial (+3s penalty); your complete answer took the point."
        )
        self.switch(second, "zh-CN")
        self.assertLessEqual(second.evaluate("document.documentElement.scrollWidth"), 320)

        # Reveal transitions to finished and the round accordion keeps the note.
        writer.submit(
            lambda: Duel.objects.filter(pk=duel.pk).update(
                clock=timezone.now() - timedelta(seconds=1)
            )
        ).result()
        summary = first.locator(".round-item summary")
        self.expect(summary).to_contain_text("Round 1")
        self.expect(summary).to_contain_text("Recording retained")
        first.locator(".round-item summary").click()
        self.expect(first.locator(".round-item")).to_contain_text(
            "Your answer was graded partial (+3s penalty); opponent won the point."
        )

        # Duel 2: first player gets partial and wins when opponent answers incorrect.
        duel2 = writer.submit(
            lambda: Duel.objects.create(
                a=self.admin,
                b=self.student,
                scope=[self.collection.pk],
                size=1,
                mode="invite",
                state="playing",
                ready_a=True,
                ready_b=True,
                clock=timezone.now() - timedelta(seconds=1),
            )
        ).result()
        writer.submit(
            Round.objects.create,
            duel=duel2,
            number=1,
            target=self.target,
            content=two_blank_content,
        ).result()
        for p in (first, second):
            p.evaluate("id => location.hash = 'room/' + id", duel2.pk)
            self.expect(p.locator("#speak")).to_be_visible()

        with patch(
            "arena.ai.judge_audio",
            return_value=(["partial", "complete"], {"voice_model": "test", "kind": "knowledge", "judge_mode": "semantic_cloze"}),
        ) as judge_a:
            first.locator("#speak").click()
            self.expect(first.locator("#finish")).to_be_visible()
            first.locator("#finish").click()
            self.expect(first.locator(".badge")).to_have_text(
                "Answer received · waiting for the result"
            )
            judge_a.assert_called_once()
        with patch(
            "arena.ai.judge_audio",
            return_value=(["complete", "incorrect"], {"voice_model": "test", "kind": "knowledge", "judge_mode": "semantic_cloze"}),
        ) as judge_b:
            second.locator("#speak").click()
            self.expect(second.locator("#finish")).to_be_visible()
            second.locator("#finish").click()
            self.expect(second.locator(".answers")).to_be_visible()
            judge_b.assert_called_once()

        self.expect(first.locator(".study-card h2")).to_have_text("You won this point")
        self.expect(first.locator(".study-card")).to_contain_text(
            "Your answer was graded partial (+3s penalty) and still won the round."
        )
        self.switch(first, "zh-CN")
        self.expect(first.locator(".study-card")).to_contain_text(
            "你的回答为半对（+3 秒罚时），依然拿下本题。"
        )
        self.expect(second.locator(".study-card h2")).to_have_text(
            "Home 获得本题的分数"
        )
        self.expect(second.locator(".study-card")).to_contain_text(
            "对手回答为半对（+3 秒罚时），依然拿下本题。"
        )
        self.switch(second, "en")
        self.expect(second.locator(".study-card")).to_contain_text(
            "Opponent answered partially (+3s penalty) and still won the round."
        )
        self.assertLessEqual(second.evaluate("document.documentElement.scrollWidth"), 320)

        # Duel 3: void round (partial vs earlier grading error) states penalty without claiming a winner.
        writer.submit(
            lambda: Duel.objects.filter(pk=duel2.pk).update(state="finished", clock=None)
        ).result()
        duel3 = writer.submit(
            lambda: Duel.objects.create(
                a=self.admin,
                b=self.student,
                scope=[self.collection.pk],
                size=1,
                mode="invite",
                state="playing",
                ready_a=True,
                ready_b=True,
                clock=timezone.now() - timedelta(seconds=1),
            )
        ).result()
        writer.submit(
            Round.objects.create,
            duel=duel3,
            number=1,
            target=self.target,
            content=two_blank_content,
        ).result()
        for p in (first, second):
            p.evaluate("id => location.hash = 'room/' + id", duel3.pk)
            self.expect(p.locator("#speak")).to_be_visible()

        with patch(
            "arena.ai.judge_audio",
            return_value=(["complete", "partial"], {"voice_model": "test", "kind": "knowledge", "judge_mode": "semantic_cloze"}),
        ) as judge_a:
            first.locator("#speak").click()
            self.expect(first.locator("#finish")).to_be_visible()
            first.locator("#finish").click()
            self.expect(first.locator(".badge")).to_have_text("答案已收到，正在等待结果")
            judge_a.assert_called_once()
        with patch("arena.ai.judge_audio", side_effect=ai.ModelError("unavailable")) as judge_b:
            second.locator("#speak").click()
            self.expect(second.locator("#finish")).to_be_visible()
            second.locator("#finish").click()
            self.expect(second.locator(".answers")).to_be_visible()
            self.assertEqual(judge_b.call_count, 2)

        self.expect(first.locator(".study-card h2")).to_have_text("本题作废 · 判题服务不可用")
        self.expect(first.locator(".study-card")).to_contain_text("你的回答为半对（+3 秒罚时）。")
        self.expect(first.locator(".study-card")).not_to_contain_text("拿下")
        self.switch(first, "en")
        self.expect(first.locator(".study-card")).to_contain_text(
            "Your answer was graded partial (+3s penalty)."
        )
        self.expect(first.locator(".study-card")).not_to_contain_text("won")
        self.expect(second.locator(".study-card h2")).to_have_text(
            "Round void · grading unavailable"
        )
        self.expect(second.locator(".study-card")).to_contain_text(
            "Opponent's answer was graded partial (+3s penalty)."
        )
        self.expect(second.locator(".study-card")).not_to_contain_text("won")
        self.switch(second, "zh-CN")
        self.expect(second.locator(".study-card")).to_contain_text("对手回答为半对（+3 秒罚时）。")
        self.expect(second.locator(".study-card")).not_to_contain_text("拿下")
        self.assertLessEqual(second.evaluate("document.documentElement.scrollWidth"), 320)

    def test_study_feedback_drawer_front_speak_and_forgot(self):
        second = Item.objects.create(
            collection=self.collection, kind="knowledge", text="Second ready item"
        )
        Card.objects.create(
            target=ensure_default_target(second),
            content={
                "prompt": "Say the ___ aloud.",
                "answers": ["Second"],
                "explanation": "Second",
            },
        )
        self.open_browser()
        page = self.page(self.live_server_url, 390)
        self.login(page, self.student)
        self.switch(page, "en")
        page.locator("nav [href='#study']").click()
        page.locator("#setup button.accent").click()
        trigger = page.locator(".ghost-feedback")
        self.expect(trigger).to_be_visible()
        # Front: question chips only, no audio notice, submit starts disabled.
        trigger.click()
        panel = page.locator(".feedback-panel")
        self.expect(panel).to_be_visible()
        self.expect(panel.locator(".chip")).to_have_count(3)
        self.expect(panel.locator(".audio-note")).to_have_count(0)
        submit = panel.locator("[data-feedback-submit]")
        self.expect(submit).to_be_disabled()
        panel.locator(".chip").nth(0).click()
        panel.locator(".chip").nth(1).click()
        self.expect(submit).to_have_text("Submit feedback (2)")
        submit.click()
        self.expect(page.locator("#notice")).to_have_text("Feedback submitted")
        self.expect(trigger).to_have_text("⚑ Reported (2)")
        self.expect(panel).to_have_count(0)
        # Reopen: submitted chips are disabled and marked as sent.
        trigger.click()
        self.expect(panel.locator(".chip.sent")).to_have_count(2)
        self.expect(panel.locator(".chip.sent").nth(0)).to_be_disabled()
        # An unsent selection survives a language switch: the chip stays
        # pressed and the localized submit count keeps its argument.
        panel.locator(".chip").nth(2).click()
        self.expect(panel.locator(".chip").nth(2)).to_have_attribute("aria-pressed", "true")
        # Switching language translates the open drawer in place.
        self.switch(page, "zh-CN")
        self.expect(panel.locator(".chip").nth(2)).to_have_attribute("aria-pressed", "true")
        self.expect(panel.locator(".chip").nth(2)).to_contain_text("一个空里需要填的内容过多")
        self.expect(submit).to_have_text("提交反馈 (1)")
        self.expect(panel.locator(".feedback-group-label")).to_have_text("题目问题")
        self.expect(panel.locator(".chip.sent").nth(0)).to_contain_text("✓ 已提交")
        self.expect(trigger).to_have_text("⚑ 已反馈 (2)")
        panel.locator(".chip").nth(2).click()
        self.expect(submit).to_have_text("提交反馈 (0)")
        # Speak back: grading chips and the audio-attached notice appear.
        page.locator("#speak").click()
        self.expect(page.locator("#cancel-recording")).to_be_visible()
        with patch(
            "arena.ai.judge_audio",
            return_value=(["complete"], {"voice_model": "test", "kind": "knowledge", "judge_mode": "semantic_cloze"}),
        ):
            page.locator("#speak").click()
            self.expect(page.locator("#next")).to_be_visible()
        self.expect(trigger).to_have_text("⚑ 已反馈 (2)")
        page.locator(".ghost-feedback").click()
        self.expect(panel.locator(".chip")).to_have_count(5)
        self.expect(panel.locator(".audio-note")).to_contain_text("将附带本次语音录音")
        grading = panel.locator(".chip").nth(3)
        self.expect(grading).to_have_attribute("aria-pressed", "false")
        grading.click()
        panel.locator("[data-feedback-submit]").click()
        # The drawer closes synchronously once the POST succeeds.
        self.expect(panel).to_have_count(0)
        writer = ThreadPoolExecutor(max_workers=1)
        self.addCleanup(writer.shutdown)
        self.assertTrue(
            writer.submit(
                lambda: Feedback.objects.filter(
                    scene="study", audio_available=True
                ).exists()
            ).result()
        )
        # Reload degrades to the no-local-audio notice; reasons persist.
        page.reload()
        self.switch(page, "zh-CN")
        trigger = page.locator(".ghost-feedback")
        self.expect(trigger).to_have_text("⚑ 已反馈 (3)")
        trigger.click()
        self.expect(panel.locator(".audio-note")).to_contain_text("未检测到本地录音缓存")
        # A supplemental grading reason still succeeds without local audio.
        panel.locator(".chip").nth(4).click()
        panel.locator("[data-feedback-submit]").click()
        self.expect(panel).to_have_count(0)
        self.expect(trigger).to_have_text("⚑ 已反馈 (4)")
        counts = writer.submit(
            lambda: list(Feedback.objects.values_list("audio_available", flat=True))
        ).result()
        # Session shuffling decides which item leads, but every row belongs
        # to the card that was reported: one audio row, one degraded row.
        self.assertEqual(sorted(counts, reverse=True), [True, False, False])
        # Forgot back: the grading group is hidden entirely.
        page.locator("#next").click()
        page.locator("#forgot").click()
        page.locator(".ghost-feedback").click()
        self.expect(panel.locator(".chip")).to_have_count(3)
        self.expect(panel.locator(".audio-note")).to_have_count(0)
        self.assertEqual(
            writer.submit(lambda: Feedback.objects.count()).result(), 3
        )

    def test_study_report_response_after_advance_is_ignored(self):
        second = Item.objects.create(
            collection=self.collection, kind="knowledge", text="Second ready item"
        )
        Card.objects.create(
            target=ensure_default_target(second),
            content={
                "prompt": "Say the ___ aloud.",
                "answers": ["Second"],
                "explanation": "Second",
            },
        )
        self.open_browser()
        page = self.page(self.live_server_url, 390)
        self.login(page, self.student)
        self.switch(page, "en")
        page.locator("nav [href='#study']").click()
        page.locator("#setup button.accent").click()
        held = []

        def hold_feedback(route):
            held.append(route)

        def cleanup_routes():
            for route in held:
                try:
                    route.abort()
                except Exception:
                    pass

        self.addCleanup(cleanup_routes)
        page.route("**/api/feedback", hold_feedback)
        page.locator(".ghost-feedback").click()
        panel = page.locator(".feedback-panel")
        self.expect(panel).to_be_visible()
        panel.locator(".chip").nth(0).click()
        with page.expect_request("**/api/feedback"):
            panel.locator("[data-feedback-submit]").click()
        page.wait_for_timeout(100)
        self.assertEqual(len(held), 1)
        # A chip change must not unlock Submit while the report is pending.
        panel.locator(".chip").nth(1).click()
        self.expect(panel.locator(".chip").nth(1)).to_have_attribute("aria-pressed", "true")
        self.expect(panel.locator("[data-feedback-submit]")).to_be_disabled()
        # Advance while the report is still in flight.
        page.locator("#skip").click()
        self.expect(page.locator(".study-card .question")).to_be_visible()
        self.expect(page.locator(".feedback-panel")).to_have_count(0)
        # Card 2 is fully usable before card 1's response lands.
        page.locator(".ghost-feedback").click()
        panel = page.locator(".feedback-panel")
        self.expect(panel).to_be_visible()
        self.expect(panel.locator(".chip")).to_have_count(3)
        panel.locator(".chip").nth(0).click()
        self.expect(panel.locator(".chip").nth(0)).to_have_attribute("aria-pressed", "true")
        self.expect(panel.locator("[data-feedback-submit]")).to_be_enabled()
        # Start card 2's own report before releasing card 1's response.
        with page.expect_request("**/api/feedback"):
            panel.locator("[data-feedback-submit]").click()
        page.wait_for_timeout(100)
        self.assertEqual(len(held), 2)
        self.expect(panel.locator("[data-feedback-submit]")).to_be_disabled()
        # Release the stale success: it must stay inert — card 2's Submit
        # stays locked, its selection and trigger are untouched, and a normal
        # click cannot resend an identical report.
        held[0].fulfill(
            status=200,
            content_type="application/json",
            body=json.dumps({"id": 1, "reported_reasons": ["trivial_point"]}),
        )
        page.wait_for_timeout(300)
        self.expect(page.locator(".ghost-feedback")).to_have_text("⚑ Feedback")
        self.expect(panel.locator(".chip").nth(0)).to_have_attribute("aria-pressed", "true")
        self.expect(panel.locator("[data-feedback-submit]")).to_be_disabled()
        self.assertEqual(len(held), 2)
        self.assertFalse(page.locator("#notice").is_visible())
        # Card 2's own report still completes normally.
        held[1].fulfill(
            status=200,
            content_type="application/json",
            body=json.dumps({"id": 2, "reported_reasons": ["too_many_blanks"]}),
        )
        page.wait_for_timeout(300)
        self.expect(page.locator(".feedback-panel")).to_have_count(0)
        self.expect(page.locator(".ghost-feedback")).to_have_text("⚑ Reported (1)")

    def test_study_speak_without_audio_acceptance_offers_no_recording(self):
        second = Item.objects.create(
            collection=self.collection, kind="knowledge", text="Second ready item"
        )
        Card.objects.create(
            target=ensure_default_target(second),
            content={
                "prompt": "Say the ___ aloud.",
                "answers": ["Second"],
                "explanation": "Second",
            },
        )
        self.open_browser()
        page = self.page(self.live_server_url, 390)
        self.login(page, self.student)
        self.switch(page, "en")
        page.locator("nav [href='#study']").click()
        page.locator("#setup button.accent").click()
        page.locator("#speak").click()
        self.expect(page.locator("#cancel-recording")).to_be_visible()
        # The grading mock must stay active until the response arrives, so the
        # test never touches a real provider even without credentials.
        with patch(
            "arena.ai.judge_audio",
            return_value=(["complete"], {"voice_model": "test", "kind": "knowledge", "judge_mode": "semantic_cloze"}),
        ):
            with page.expect_response("**/api/study/act") as graded:
                page.locator("#speak").click()
            real_back = graded.value.json()
        self.assertEqual(graded.value.status, 200)
        self.assertTrue(real_back["audio_accepted"])
        self.expect(page.locator("#next")).to_be_visible()
        # A late Speak upload graded elsewhere must fall back to the
        # no-audio path: reply with the real back but audio_accepted false.
        page.locator("#next").click()
        self.expect(page.locator("#speak")).to_be_visible()
        already_graded = dict(real_back)
        already_graded["position"] = 1
        already_graded["audio_accepted"] = False
        page.route(
            "**/api/study/act",
            lambda route: route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps(already_graded),
            ),
        )
        page.locator("#speak").click()
        page.locator("#speak").click()
        self.expect(page.locator("#next")).to_be_visible()
        page.locator(".ghost-feedback").click()
        panel = page.locator(".feedback-panel")
        self.expect(panel).to_be_visible()
        self.expect(panel.locator(".chip")).to_have_count(5)
        self.expect(panel.locator(".audio-note")).to_contain_text(
            "Local recording unavailable"
        )

    def test_study_feedback_error_is_localized_and_state_restored(self):
        self.open_browser()
        page = self.page(self.live_server_url, 390)
        self.login(page, self.student)
        page.locator("nav [href='#study']").click()
        page.locator("#setup button.accent").click()
        page.locator(".ghost-feedback").click()
        panel = page.locator(".feedback-panel")
        self.expect(panel).to_be_visible()
        panel.locator(".chip").nth(0).click()
        panel.locator("[data-feedback-submit]").click()
        self.expect(page.locator("#notice")).to_have_text("反馈已提交")
        # A rejected duplicate keeps the drawer controls consistent with the
        # current selection instead of blanket-resetting them.
        page.route(
            "**/api/feedback",
            lambda route: route.fulfill(
                status=409,
                content_type="application/json",
                body=json.dumps({"error": "These reasons were already reported."}),
            ),
        )
        page.locator(".ghost-feedback").click()
        self.expect(panel.locator(".chip.sent").nth(0)).to_be_disabled()
        panel.locator(".chip").nth(1).click()
        panel.locator("[data-feedback-submit]").click()
        self.expect(page.locator("#notice")).to_have_text("这些原因已经反馈过。")
        self.assertEqual(
            panel.locator(".chip").nth(1).get_attribute("aria-pressed"), "true"
        )
        self.expect(panel.locator("[data-feedback-submit]")).to_be_enabled()

    def test_study_feedback_panel_placement_and_trigger_states(self):
        self.open_browser()
        page = self.page(self.live_server_url, 1200)
        self.login(page, self.student)
        self.switch(page, "en")
        page.locator("nav [href='#study']").click()
        page.locator("#setup button.accent").click()
        trigger = page.locator(".ghost-feedback")
        self.expect(trigger).to_be_visible()
        self.assertGreaterEqual(trigger.bounding_box()["height"], 44)
        card_box = page.locator(".study-card").bounding_box()
        before = trigger.bounding_box()
        self.assertGreater(
            before["x"] + before["width"] / 2, card_box["x"] + card_box["width"] * 0.6
        )
        # The panel renders below the header row and never moves the trigger.
        trigger.click()
        panel = page.locator(".feedback-panel")
        self.expect(panel).to_be_visible()
        eyebrow = page.locator(".eyebrow").bounding_box()
        self.assertGreaterEqual(panel.bounding_box()["y"], eyebrow["y"] + eyebrow["height"])
        after = trigger.bounding_box()
        self.assertAlmostEqual(before["x"], after["x"], delta=1)
        trigger.click()
        self.expect(panel).to_have_count(0)
        # Reporting turns the trigger soft green (44px hit area preserved).
        page.locator(".ghost-feedback").click()
        panel.locator(".chip").nth(0).click()
        panel.locator("[data-feedback-submit]").click()
        self.expect(page.locator("#notice")).to_have_text("Feedback submitted")
        self.expect(trigger).to_have_text("⚑ Reported (1)")
        page.wait_for_timeout(200)
        self.assertEqual(
            trigger.evaluate("el => getComputedStyle(el).backgroundColor"),
            "rgb(242, 248, 244)",
        )
        self.assertEqual(
            trigger.evaluate("el => getComputedStyle(el).color"), "rgb(36, 102, 68)"
        )
        self.assertGreaterEqual(trigger.bounding_box()["height"], 44)
        # Mobile: the panel still sits below the header row.
        page.set_viewport_size({"width": 390, "height": 820})
        page.wait_for_timeout(100)
        page.locator(".ghost-feedback").click()
        self.expect(page.locator(".feedback-panel")).to_be_visible()
        eyebrow = page.locator(".eyebrow").bounding_box()
        self.assertGreaterEqual(
            page.locator(".feedback-panel").bounding_box()["y"],
            eyebrow["y"] + eyebrow["height"],
        )

    def test_study_act_response_keeps_acknowledged_reasons(self):
        self.open_browser()
        page = self.page(self.live_server_url, 390)
        self.login(page, self.student)
        self.switch(page, "en")
        page.locator("nav [href='#study']").click()
        page.locator("#setup button.accent").click()
        held_feedback, held_acts = [], []

        def hold_feedback(route):
            held_feedback.append(route)

        def hold_forgot(route):
            payload = json.loads(route.request.post_data or "{}")
            if payload.get("action") == "forgot":
                held_acts.append(route)
            else:
                route.continue_()

        def cleanup_routes():
            for route in [*held_feedback, *held_acts]:
                try:
                    route.abort()
                except Exception:
                    pass

        self.addCleanup(cleanup_routes)
        page.route("**/api/feedback", hold_feedback)
        page.route("**/api/study/act", hold_forgot)
        # A report is submitted while the front card is still unanswered...
        page.locator(".ghost-feedback").click()
        panel = page.locator(".feedback-panel")
        self.expect(panel).to_be_visible()
        panel.locator(".chip").nth(0).click()
        with page.expect_request("**/api/feedback"):
            panel.locator("[data-feedback-submit]").click()
        page.wait_for_timeout(100)
        # ...and a Forgot act is started while that report is still in flight.
        page.locator("#forgot").click()
        page.wait_for_timeout(100)
        self.assertEqual(len(held_feedback), 1)
        self.assertEqual(len(held_acts), 1)
        # The report lands first: the front card shows it.
        held_feedback[0].fulfill(
            status=200,
            content_type="application/json",
            body=json.dumps({"id": 1, "reported_reasons": ["trivial_point"]}),
        )
        page.wait_for_timeout(200)
        self.expect(page.locator(".ghost-feedback")).to_have_text("⚑ Reported (1)")
        # The older Forgot response — built before the report — must not undo it.
        held_acts[0].continue_()
        self.expect(page.locator("#next")).to_be_visible()
        self.expect(page.locator(".ghost-feedback")).to_have_text("⚑ Reported (1)")
        page.locator(".ghost-feedback").click()
        self.expect(page.locator(".feedback-panel .chip.sent")).to_have_count(1)
        self.expect(page.locator(".feedback-panel .chip.sent").nth(0)).to_be_disabled()

    def test_study_delayed_report_reply_keeps_newer_reasons(self):
        self.open_browser()
        page = self.page(self.live_server_url, 390)
        self.login(page, self.student)
        self.switch(page, "en")
        page.locator("nav [href='#study']").click()
        page.locator("#setup button.accent").click()
        held = []

        def hold_feedback(route):
            held.append(route)

        def cleanup_routes():
            for route in held:
                try:
                    route.abort()
                except Exception:
                    pass

        self.addCleanup(cleanup_routes)
        page.route("**/api/feedback", hold_feedback)
        # Hold the first report (trivial_point) while it is in flight...
        page.locator(".ghost-feedback").click()
        panel = page.locator(".feedback-panel")
        self.expect(panel).to_be_visible()
        panel.locator(".chip").nth(0).click()
        with page.expect_request("**/api/feedback"):
            panel.locator("[data-feedback-submit]").click()
        page.wait_for_timeout(100)
        self.assertEqual(len(held), 1)
        # ...then save a newer reason for the same user/card server-side, so
        # the next snapshot knows more than the still-pending reply will.
        writer = ThreadPoolExecutor(max_workers=1)

        def save_newer_reason():
            Feedback.objects.create(
                user=self.student,
                item=self.item,
                scene="study",
                card=Card.objects.get(target__item=self.item),
                reasons=["too_many_blanks"],
                snapshot={"scene": "study"},
            )

        writer.submit(save_newer_reason).result()
        writer.shutdown()
        # The Forgot act applies the newer snapshot first: it shows one sent
        # reason (the pending trivial_point is not saved yet).
        page.locator("#forgot").click()
        self.expect(page.locator("#next")).to_be_visible()
        self.expect(page.locator(".ghost-feedback")).to_have_text("⚑ Reported (1)")
        # Delivering the older report reply must union, not replace: the back
        # keeps both reasons and both chips stay sent.
        held[0].fulfill(
            status=200,
            content_type="application/json",
            body=json.dumps({"id": 1, "reported_reasons": ["trivial_point"]}),
        )
        page.wait_for_timeout(300)
        self.expect(page.locator(".ghost-feedback")).to_have_text("⚑ Reported (2)")
        page.locator(".ghost-feedback").click()
        self.expect(page.locator(".feedback-panel .chip.sent")).to_have_count(2)
        self.expect(page.locator(".feedback-panel .chip.sent").nth(0)).to_be_disabled()
        self.expect(page.locator(".feedback-panel .chip.sent").nth(1)).to_be_disabled()
        self.expect(page.locator(".feedback-panel .chip:not(.sent)")).to_have_count(1)

    def test_study_sent_chip_is_pruned_from_selection_after_snapshot(self):
        self.open_browser()
        page = self.page(self.live_server_url, 390)
        self.login(page, self.student)
        self.switch(page, "en")
        page.locator("nav [href='#study']").click()
        page.locator("#setup button.accent").click()

        def save_but_drop_reply(route):
            route.fetch()  # the real POST saves on the local server
            route.abort()  # the reply is lost, like a network failure

        page.route("**/api/feedback", save_but_drop_reply, times=1)
        # Submit a question reason on the front; its reply never arrives.
        page.locator(".ghost-feedback").click()
        panel = page.locator(".feedback-panel")
        self.expect(panel).to_be_visible()
        panel.locator(".chip").nth(0).click()
        panel.locator("[data-feedback-submit]").click()
        self.expect(page.locator("#notice")).to_be_visible()
        # Forgot applies the newer snapshot: the chip is Sent and disabled...
        page.locator("#forgot").click()
        self.expect(page.locator("#next")).to_be_visible()
        self.expect(page.locator(".ghost-feedback")).to_have_text("⚑ Reported (1)")
        self.expect(page.locator(".feedback-panel .chip.sent")).to_have_count(1)
        self.expect(page.locator(".feedback-panel .chip.sent").nth(0)).to_be_disabled()
        # ...but it must no longer count as a selection: Submit shows (0)
        # and is disabled, so no duplicate POST can be sent.
        self.expect(page.locator(".feedback-panel")).to_be_visible()
        self.expect(page.locator("[data-feedback-submit]")).to_be_disabled()
        self.expect(page.locator("[data-feedback-submit]")).to_have_text("Submit feedback (0)")
        # Selecting one fresh reason sends only that reason (the one-shot
        # route is spent, so this POST reaches the server normally).
        page.locator(".feedback-panel .chip:not(.sent)").nth(0).click()
        with page.expect_request("**/api/feedback") as captured:
            page.locator("[data-feedback-submit]").click()
        payload = json.loads(captured.value.post_data)
        self.assertEqual(payload["reasons"], ["too_many_blanks"])
        self.expect(page.locator(".feedback-panel")).to_have_count(0)
        self.expect(page.locator(".ghost-feedback")).to_have_text("⚑ Reported (2)")

    def test_study_mobile_back_trigger_stays_top_right_with_long_title(self):
        long_collection = Collection.objects.create(name="Long titles", tags=["T"])
        long_item = Item.objects.create(
            collection=long_collection,
            kind="knowledge",
            title=("An extraordinarily long learning item title for layout testing " * 2)[:126],
            text="Long",
        )
        Card.objects.create(
            target=ensure_default_target(long_item),
            content={
                "prompt": "Say the ___ aloud.",
                "answers": ["Long"],
                "explanation": "Long",
            },
        )
        self.open_browser()
        page = self.page(self.live_server_url, 390)
        self.login(page, self.student)
        self.switch(page, "en")
        page.locator("nav [href='#study']").click()
        # Only the long-title collection is studied, so the back is deterministic.
        for box in page.locator("#setup [name=collections]").all():
            box.set_checked(box.input_value() == str(long_collection.pk))
        page.locator("#setup button.accent").click()
        trigger = page.locator(".ghost-feedback")
        self.expect(trigger).to_be_visible()
        # Forgot reveals the back with its long title on a mobile viewport.
        page.locator("#forgot").click()
        self.expect(page.locator("#next")).to_be_visible()
        card_box = page.locator(".study-card").bounding_box()
        box = trigger.bounding_box()
        self.assertGreater(
            box["x"] + box["width"] / 2, card_box["x"] + card_box["width"] * 0.6
        )
        self.assertLessEqual(
            page.evaluate("document.scrollingElement.scrollWidth"), 390
        )
        # The drawer still opens below the header row.
        trigger.click()
        panel = page.locator(".feedback-panel")
        self.expect(panel).to_be_visible()
        eyebrow = page.locator(".eyebrow").bounding_box()
        self.assertGreaterEqual(panel.bounding_box()["y"], eyebrow["y"] + eyebrow["height"])
        after = trigger.bounding_box()
        self.assertAlmostEqual(box["x"], after["x"], delta=1)

    def test_admin_feedback_page_filters_audio_toggle_and_student_fallback(self):
        self.open_browser()
        page = self.page(self.live_server_url, 1280)
        self.login(page, self.student)
        self.switch(page, "en")
        page.locator("nav [href='#study']").click()
        page.locator("#setup button.accent").click()
        # The student submits one question report and one grading report
        # whose verified WAV recording is retained on the server.
        page.locator(".ghost-feedback").click()
        panel = page.locator(".feedback-panel")
        self.expect(panel).to_be_visible()
        panel.locator(".chip").nth(0).click()
        panel.locator("[data-feedback-submit]").click()
        self.expect(panel).to_have_count(0)
        page.locator("#speak").click()
        self.expect(page.locator("#cancel-recording")).to_be_visible()
        with patch(
            "arena.ai.judge_audio",
            return_value=(["complete"], {"voice_model": "test", "kind": "knowledge", "judge_mode": "semantic_cloze"}),
        ):
            page.locator("#speak").click()
            self.expect(page.locator("#next")).to_be_visible()
        page.locator(".ghost-feedback").click()
        panel.locator(".chip").nth(3).click()
        panel.locator("[data-feedback-submit]").click()
        self.expect(panel).to_have_count(0)
        # Students are routed safely away from #feedback and see no link.
        self.expect(page.locator("nav [href='#feedback']")).to_have_count(0)
        page.evaluate("location.hash = '#feedback'")
        self.expect(page.locator(".metrics")).to_be_visible()

        # The admin reaches the new page through the #admin header link.
        admin_page = self.page(self.live_server_url, 1280)
        self.login(admin_page, self.admin)
        self.switch(admin_page, "en")
        # Entry performs exactly one list request (no duplicate startup GET).
        list_requests = []
        admin_page.on(
            "request",
            lambda r: list_requests.append(r.url)
            if "/api/admin/feedback" in r.url
            else None,
        )
        admin_page.locator("nav [href='#admin']").click()
        admin_page.locator(".page-head a[href='#feedback']").click()
        self.expect(admin_page.locator("h1")).to_have_text("User feedback")
        self.assertEqual(len(list_requests), 1)
        self.expect(admin_page.locator(".cli-hint")).to_contain_text("export_feedback")
        cards = admin_page.locator(".fb-card")
        self.expect(cards).to_have_count(2)
        self.expect(admin_page.locator(".intro .meta")).to_have_text("2 / 2")
        # Newest first: the grading report with its protected audio player.
        first = cards.nth(0)
        audio = first.locator("audio")
        self.expect(audio).to_have_count(1)
        src = audio.get_attribute("src")
        self.assertRegex(src, r"/api/admin/feedback/\d+/audio")
        self.expect(first.locator(".chip")).to_have_text("Correct but marked wrong")
        first.locator("details summary").click()
        self.expect(first.locator("pre")).to_contain_text("Say ___ aloud.")
        # The stream serves the exact retained WAV to this staff session.
        resp = admin_page.request.get(self.live_server_url + src)
        self.assertEqual(resp.status, 200)
        self.assertEqual(resp.headers["content-type"], "audio/wav")
        self.assertTrue(resp.body().startswith(b"RIFF"))
        # And Chromium actually plays that protected stream natively.
        audio.evaluate("el => el.play()")
        admin_page.wait_for_function(
            "() => { const el = document.querySelector('.fb-card audio');"
            " return el && (el.ended || el.currentTime > 0.1); }",
            timeout=5000,
        )
        # Reason filter narrows to the grading report only, and the rebuilt
        # controls keep the committed selection visible.
        admin_page.locator(".searchbar select[name=reason]").select_option(
            "correct_marked_wrong"
        )
        admin_page.locator(".searchbar button").click()
        self.expect(cards).to_have_count(1)
        self.assertEqual(
            admin_page.locator(".searchbar select[name=reason]").input_value(),
            "correct_marked_wrong",
        )
        # Mark it resolved, then filter by status.
        admin_page.locator("[data-toggle]").click()
        self.expect(admin_page.locator(".fb-card.resolved")).to_have_count(1)
        admin_page.locator(".searchbar select[name=status]").select_option("resolved")
        # The card count stays 1 across this render; wait for the committed
        # query response so the next click cannot race the render.
        with admin_page.expect_response(
            lambda r: "status=resolved" in r.url and r.request.method == "GET"
        ):
            admin_page.locator(".searchbar button").click()
        self.expect(cards).to_have_count(1)
        # Applying a second filter preserves the first committed one.
        self.assertEqual(
            admin_page.locator(".searchbar select[name=reason]").input_value(),
            "correct_marked_wrong",
        )
        self.assertEqual(
            admin_page.locator(".searchbar select[name=status]").input_value(),
            "resolved",
        )
        self.expect(admin_page.locator(".fb-card.resolved")).to_have_count(1)
        # Reopening while filtered leaves the clean empty state.
        admin_page.locator("[data-toggle]").click()
        self.expect(admin_page.locator(".empty")).to_be_visible()
        admin_page.locator(".searchbar select[name=status]").select_option("")
        admin_page.locator(".searchbar button").click()
        # The committed reason filter survives the status reset; only the
        # grading report matches until the reason filter is cleared too.
        self.expect(cards).to_have_count(1)
        self.assertEqual(
            admin_page.locator(".searchbar select[name=reason]").input_value(),
            "correct_marked_wrong",
        )
        admin_page.locator(".searchbar select[name=reason]").select_option("")
        admin_page.locator(".searchbar button").click()
        self.expect(cards).to_have_count(2)
        self.expect(admin_page.locator(".fb-card.resolved")).to_have_count(0)
        # Every string localizes, including the toggle button.
        self.switch(admin_page, "zh-CN")
        self.expect(admin_page.locator("h1")).to_have_text("用户反馈")
        self.expect(
            admin_page.locator(".fb-card [data-toggle]").first
        ).to_have_text("标记为已处理")
        self.expect(
            admin_page.locator(".searchbar select[name=status] option:checked")
        ).to_have_text("全部状态")
        # The scene reference is built from localized templates, not a
        # pre-rendered English string from the server.
        meta = admin_page.locator(".fb-card .meta").first
        self.expect(meta).to_contain_text("评分")
        self.assertNotIn("card ", meta.inner_text())

    def test_admin_feedback_pagination_failed_next_retry_and_narrow_snapshot(self):
        writer = ThreadPoolExecutor(max_workers=1)
        self.addCleanup(writer.shutdown)

        def make_rows():
            item = Item.objects.create(
                collection=self.collection,
                kind="knowledge",
                title="Extra",
                text="Ready extras",
            )
            card = Card.objects.create(target=ensure_default_target(item), content=self.content)
            duel = Duel.objects.create(
                a=self.admin, b=self.student, scope=[1], size=1, mode="invite"
            )
            turn = Round.objects.create(duel=duel, number=1, target=ensure_default_target(item))
            for _ in range(26):
                Feedback.objects.create(
                    user=self.student,
                    item=item,
                    scene="study",
                    card=card,
                    categories=["question"],
                    categories_csv=",question,",
                    reasons=["trivial_point"],
                    reasons_csv=",trivial_point,",
                    snapshot={"scene": "study", "item": {"text": "X" * 340}},
                    status="open",
                )
            Feedback.objects.create(
                user=self.student,
                item=item,
                scene="duel",
                duel=duel,
                round=turn,
                categories=["question"],
                categories_csv=",question,",
                reasons=["trivial_point"],
                reasons_csv=",trivial_point,",
                snapshot={"scene": "duel", "round": {"number": 1}},
                status="open",
            )
            return duel

        duel = writer.submit(make_rows).result()
        self.open_browser()
        admin_page = self.page(self.live_server_url, 1280)
        self.login(admin_page, self.admin)
        self.switch(admin_page, "en")
        admin_page.locator("nav [href='#admin']").click()
        admin_page.locator(".page-head a[href='#feedback']").click()
        self.expect(admin_page.locator("h1")).to_have_text("User feedback")
        self.expect(admin_page.locator(".intro .meta")).to_have_text("25 / 27")
        cards = admin_page.locator(".fb-card")
        self.expect(cards).to_have_count(25)
        # The duel row carries localized numeric identifiers, not English text.
        self.expect(cards.first.locator(".meta")).to_contain_text(
            f"Duel {duel.pk} · Round 1"
        )
        # A failed Next must neither paint new rows nor skip a page: the
        # committed query stays page 1 and the retry repeats the same request.
        blocked = {"hit": False}

        def fail_first_page_two(route):
            if "page=2" in route.request.url and not blocked["hit"]:
                blocked["hit"] = True
                route.abort()
            else:
                route.continue_()

        admin_page.route("**/api/admin/feedback*", fail_first_page_two)
        admin_page.locator("#more").click()
        self.expect(admin_page.locator("#notice")).not_to_have_text("")
        self.expect(cards).to_have_count(25)
        self.expect(admin_page.locator("#more")).to_be_visible()
        with admin_page.expect_response(
            lambda r: "page=2" in r.url and r.request.method == "GET"
        ):
            admin_page.locator("#more").click()
        self.expect(cards).to_have_count(2)
        self.expect(admin_page.locator(".intro .meta")).to_have_text("2 / 27")
        admin_page.unroute("**/api/admin/feedback*")
        # Back to page 1 via the committed pager.
        with admin_page.expect_response(
            lambda r: "page=1" in r.url and r.request.method == "GET"
        ):
            admin_page.locator("#prev").click()
        self.expect(cards).to_have_count(25)
        # At phone width a long frozen snapshot must not widen the page, with
        # the debug disclosure open.
        narrow = self.page(self.live_server_url, 390)
        self.login(narrow, self.admin)
        self.switch(narrow, "en")
        narrow.locator("nav [href='#admin']").click()
        narrow.locator(".page-head a[href='#feedback']").click()
        self.expect(narrow.locator("h1")).to_have_text("User feedback")
        self.assertLessEqual(
            narrow.evaluate("document.documentElement.scrollWidth"), 391
        )
        narrow.locator(".fb-card").nth(1).locator("details summary").click()
        self.expect(narrow.locator(".fb-card").nth(1).locator("pre")).to_be_visible()
        self.assertLessEqual(
            narrow.evaluate("document.documentElement.scrollWidth"), 391
        )

    def test_admin_status_refresh_keeps_submitted_filter(self):
        writer = ThreadPoolExecutor(max_workers=1)
        self.addCleanup(writer.shutdown)

        def make_rows():
            item = Item.objects.create(
                collection=self.collection,
                kind="knowledge",
                title="Overlap",
                text="Ready overlap",
            )
            card = Card.objects.create(target=ensure_default_target(item), content=self.content)
            Feedback.objects.create(
                user=self.student,
                item=item,
                scene="study",
                card=card,
                categories=["question"],
                categories_csv=",question,",
                reasons=["trivial_point"],
                reasons_csv=",trivial_point,",
                snapshot={"scene": "study", "item": {"text": "Ready overlap"}},
                status="open",
            )
            Feedback.objects.create(
                user=self.student,
                item=item,
                scene="study",
                card=card,
                categories=["grading"],
                categories_csv=",grading,",
                reasons=["correct_marked_wrong"],
                reasons_csv=",correct_marked_wrong,",
                snapshot={"scene": "study", "item": {"text": "Ready overlap"}},
                status="open",
            )

        writer.submit(make_rows).result()
        self.open_browser()
        admin_page = self.page(self.live_server_url, 1280)
        self.login(admin_page, self.admin)
        self.switch(admin_page, "en")
        admin_page.locator("nav [href='#admin']").click()
        admin_page.locator(".page-head a[href='#feedback']").click()
        self.expect(admin_page.locator("h1")).to_have_text("User feedback")
        self.expect(admin_page.locator(".fb-card")).to_have_count(2)
        from . import feedback as feedback_mod

        real_nickname = feedback_mod.nickname

        def slow_resolved_by(user):
            # Only the status response names the admin (resolved_by), so the
            # reply is delayed while everything else stays fast.
            if user.pk == self.admin.pk:
                time.sleep(1.5)
            return real_nickname(user)

        with patch("arena.feedback.nickname", slow_resolved_by):
            admin_page.locator("[data-toggle]").first.click()
            # While the status reply is in flight, apply the Grading filter.
            admin_page.locator(".searchbar select[name=category]").select_option(
                "grading"
            )
            with admin_page.expect_response(
                lambda r: "category=grading" in r.url and r.request.method == "GET"
            ):
                admin_page.locator(".searchbar button").click()
            self.assertEqual(
                admin_page.locator(".searchbar select[name=category]").input_value(),
                "grading",
            )
            self.expect(admin_page.locator(".intro .meta")).to_have_text("1 / 1")
        # The delayed status reply must refresh the latest user query (the
        # grading filter), never the older unfiltered one.
        self.expect(admin_page.locator(".intro .meta")).to_have_text(
            "1 / 1", timeout=6000
        )
        self.assertEqual(
            admin_page.locator(".searchbar select[name=category]").input_value(),
            "grading",
        )
        self.expect(admin_page.locator(".fb-card")).to_have_count(1)
        self.expect(admin_page.locator(".fb-card.resolved")).to_have_count(1)

    def test_admin_failed_refresh_keeps_successful_apply(self):
        writer = ThreadPoolExecutor(max_workers=1)
        self.addCleanup(writer.shutdown)

        def make_rows():
            item = Item.objects.create(
                collection=self.collection,
                kind="knowledge",
                title="Overlap",
                text="Ready overlap",
            )
            card = Card.objects.create(target=ensure_default_target(item), content=self.content)
            Feedback.objects.create(
                user=self.student,
                item=item,
                scene="study",
                card=card,
                categories=["question"],
                categories_csv=",question,",
                reasons=["trivial_point"],
                reasons_csv=",trivial_point,",
                snapshot={"scene": "study", "item": {"text": "Ready overlap"}},
                status="open",
            )
            Feedback.objects.create(
                user=self.student,
                item=item,
                scene="study",
                card=card,
                categories=["grading"],
                categories_csv=",grading,",
                reasons=["correct_marked_wrong"],
                reasons_csv=",correct_marked_wrong,",
                snapshot={"scene": "study", "item": {"text": "Ready overlap"}},
                status="open",
            )

        writer.submit(make_rows).result()
        self.open_browser()
        admin_page = self.page(self.live_server_url, 1280)
        self.login(admin_page, self.admin)
        self.switch(admin_page, "en")
        admin_page.locator("nav [href='#admin']").click()
        admin_page.locator(".page-head a[href='#feedback']").click()
        self.expect(admin_page.locator("h1")).to_have_text("User feedback")
        self.expect(admin_page.locator(".fb-card")).to_have_count(2)
        # Park the successful status write and the successful Apply reply.
        parked_status = []
        parked_list = []

        def park_status(route):
            parked_status.append((route, route.fetch()))

        def park_list(route):
            if parked_list:
                route.continue_()
                return
            parked_list.append((route, route.fetch()))

        admin_page.route("**/api/admin/feedback/*/status", park_status)
        admin_page.route("**/api/admin/feedback*", park_list)
        self.addCleanup(lambda: admin_page.unroute("**/api/admin/feedback/*/status"))
        self.addCleanup(lambda: admin_page.unroute("**/api/admin/feedback*"))
        admin_page.locator("[data-toggle]").first.click()
        deadline = time.time() + 5
        while not parked_status and time.time() < deadline:
            admin_page.wait_for_timeout(50)
        self.assertTrue(parked_status, "the status reply was never captured")
        admin_page.locator(".searchbar select[name=category]").select_option("grading")
        admin_page.locator(".searchbar button").click()
        deadline = time.time() + 5
        while not parked_list and time.time() < deadline:
            admin_page.wait_for_timeout(50)
        self.assertTrue(parked_list, "the apply reply was never captured")

        def fail_refresh(route):
            route.abort()

        admin_page.route("**/api/admin/feedback*", fail_refresh)
        self.addCleanup(lambda: admin_page.unroute("**/api/admin/feedback*"))
        # Deliver the status reply: the refresh it triggers must wait for the
        # in-flight Apply to settle, then fail without discarding anything.
        parked_status[0][0].fulfill(response=parked_status[0][1])
        # Deliver the successful Apply reply: it must commit without another
        # click even though the refresh failed in between.
        parked_list[0][0].fulfill(response=parked_list[0][1])
        self.expect(admin_page.locator(".intro .meta")).to_have_text("1 / 1")
        self.assertEqual(
            admin_page.locator(".searchbar select[name=category]").input_value(),
            "grading",
        )
        self.expect(admin_page.locator(".fb-card")).to_have_count(1)
        self.expect(admin_page.locator(".fb-card.resolved")).to_have_count(1)
        # The failed refresh surfaced its error without touching the list.
        self.expect(admin_page.locator("#notice")).to_be_visible()

    def test_admin_failed_user_read_keeps_saved_status(self):
        card = Card.objects.filter(target__item=self.item).first()
        Feedback.objects.create(
            user=self.student,
            item=self.item,
            scene="study",
            card=card,
            categories=["question"],
            categories_csv=",question,",
            reasons=["trivial_point"],
            reasons_csv=",trivial_point,",
            snapshot={"scene": "study", "item": {"text": self.item.text}},
            status="open",
        )
        Feedback.objects.create(
            user=self.student,
            item=self.item,
            scene="study",
            card=card,
            categories=["grading"],
            categories_csv=",grading,",
            reasons=["correct_marked_wrong"],
            reasons_csv=",correct_marked_wrong,",
            snapshot={"scene": "study", "item": {"text": self.item.text}},
            status="open",
        )
        self.open_browser()
        admin_page = self.page(self.live_server_url, 1280)
        self.login(admin_page, self.admin)
        self.switch(admin_page, "en")
        admin_page.locator("nav [href='#admin']").click()
        admin_page.locator(".page-head a[href='#feedback']").click()
        self.expect(admin_page.locator("h1")).to_have_text("User feedback")
        self.expect(admin_page.locator(".fb-card")).to_have_count(2)
        # Park the successful status write and the pending user Apply read.
        parked_status = []
        parked_list = []

        def park_status(route):
            parked_status.append((route, route.fetch()))

        def park_list(route):
            if parked_list:
                route.continue_()
                return
            parked_list.append((route, route.fetch()))

        admin_page.route("**/api/admin/feedback/*/status", park_status)
        admin_page.route("**/api/admin/feedback*", park_list)
        self.addCleanup(lambda: admin_page.unroute("**/api/admin/feedback/*/status"))
        self.addCleanup(lambda: admin_page.unroute("**/api/admin/feedback*"))
        admin_page.locator("[data-toggle]").first.click()
        deadline = time.time() + 5
        while not parked_status and time.time() < deadline:
            admin_page.wait_for_timeout(50)
        self.assertTrue(parked_status, "the status reply was never captured")
        admin_page.locator(".searchbar select[name=category]").select_option("grading")
        admin_page.locator(".searchbar button").click()
        deadline = time.time() + 5
        while not parked_list and time.time() < deadline:
            admin_page.wait_for_timeout(50)
        self.assertTrue(parked_list, "the apply read was never captured")
        # Deliver the saved write, then fail only the pending user read: the
        # status handler must settle it without inheriting the error and
        # reconcile the saved status on the committed page — no extra click.
        parked_status[0][0].fulfill(response=parked_status[0][1])
        parked_list[0][0].abort()
        # The refresh render is the sync point: the entry render shows no
        # resolved card, so this expect waits for the reconciled view.
        self.expect(admin_page.locator(".fb-card.resolved")).to_have_count(1)
        self.expect(admin_page.locator(".intro .meta")).to_have_text("2 / 2")
        self.assertEqual(
            admin_page.locator(".searchbar select[name=category]").input_value(),
            "",
        )
        self.expect(admin_page.locator(".fb-card")).to_have_count(2)
        # The failed user read owns its error notice; its query is not applied.
        self.expect(admin_page.locator("#notice")).to_be_visible()

    def test_admin_failed_apply_keeps_successful_refresh(self):
        card = Card.objects.filter(target__item=self.item).first()
        Feedback.objects.create(
            user=self.student,
            item=self.item,
            scene="study",
            card=card,
            categories=["question"],
            categories_csv=",question,",
            reasons=["trivial_point"],
            reasons_csv=",trivial_point,",
            snapshot={"scene": "study", "item": {"text": self.item.text}},
            status="open",
        )
        Feedback.objects.create(
            user=self.student,
            item=self.item,
            scene="study",
            card=card,
            categories=["grading"],
            categories_csv=",grading,",
            reasons=["correct_marked_wrong"],
            reasons_csv=",correct_marked_wrong,",
            snapshot={"scene": "study", "item": {"text": self.item.text}},
            status="open",
        )
        self.open_browser()
        admin_page = self.page(self.live_server_url, 1280)
        self.login(admin_page, self.admin)
        self.switch(admin_page, "en")
        admin_page.locator("nav [href='#admin']").click()
        admin_page.locator(".page-head a[href='#feedback']").click()
        self.expect(admin_page.locator("h1")).to_have_text("User feedback")
        self.expect(admin_page.locator(".fb-card")).to_have_count(2)
        # Commit the Open filter so the saved status changes membership.
        admin_page.locator(".searchbar select[name=status]").select_option("open")
        admin_page.locator(".searchbar button").click()
        self.expect(admin_page.locator(".intro .meta")).to_have_text("2 / 2")
        # The real status write finishes; its reconciliation GET is parked.
        parked_list = []

        def park_list(route):
            if parked_list:
                route.continue_()
                return
            parked_list.append((route, route.fetch()))

        admin_page.route("**/api/admin/feedback*", park_list)
        self.addCleanup(lambda: admin_page.unroute("**/api/admin/feedback*"))
        admin_page.locator("[data-toggle]").first.click()
        deadline = time.time() + 5
        while not parked_list and time.time() < deadline:
            admin_page.wait_for_timeout(50)
        self.assertTrue(parked_list, "the refresh reply was never captured")

        def fail_apply(route):
            fail_armed["on"] = False
            route.abort()

        fail_armed = {"on": True}
        admin_page.route("**/api/admin/feedback*", fail_apply)
        self.addCleanup(lambda: admin_page.unroute("**/api/admin/feedback*"))
        # Start Apply Grading while the refresh is outstanding and fail only
        # its GET.
        admin_page.locator(".searchbar select[name=category]").select_option("grading")
        admin_page.locator(".searchbar button").click()
        # Release the successful refresh: the newer read failed without
        # rendering, so the reconciliation for the still committed Open query
        # must win — the saved row leaves the list with the correct total.
        parked_list[0][0].fulfill(response=parked_list[0][1])
        self.expect(admin_page.locator(".intro .meta")).to_have_text("1 / 1")
        self.expect(admin_page.locator(".fb-card")).to_have_count(1)
        self.expect(admin_page.locator(".fb-card.resolved")).to_have_count(0)
        # The failed Apply is not silently applied and keeps its error.
        self.assertEqual(
            admin_page.locator(".searchbar select[name=category]").input_value(),
            "",
        )
        self.expect(admin_page.locator("#notice")).to_be_visible()
    def test_duel_reveal_pause_polling_safe_drawer_and_finished_review(self):
        duel = Duel.objects.create(
            a=self.admin,
            b=self.student,
            scope=[self.collection.pk],
            size=1,
            mode="invite",
            state="ready",
        )
        Round.objects.create(duel=duel, number=1, target=ensure_default_target(self.item), content=self.content)
        self.open_browser()
        first = self.page(self.live_server_url, 1280)
        self.login(first, self.admin)
        self.switch(first, "en")
        # The student keeps the default zh-CN locale for banner assertions.
        second = self.page(self.live_server_url, 1280)
        self.login(second, self.student)
        for page in (first, second):
            page.evaluate("id => location.hash = 'room/' + id", duel.pk)
            page.locator("#ready").click()
        # Home wins the point with a correct spoken answer; the reveal timer
        # bar replaces the plain countdown text.
        with patch(
            "arena.ai.judge_audio",
            return_value=(["complete"], {"voice_model": "test", "kind": "knowledge", "judge_mode": "semantic_cloze"}),
        ):
            first.locator("#speak").click()
            self.expect(first.locator("#finish")).to_be_visible()
            # The fake mic needs a beat to buffer frames; stopping instantly
            # can flush an empty WAV that the server rejects.
            first.wait_for_timeout(400)
            first.locator("#finish").click()
            self.expect(first.locator(".timer-bar")).to_be_visible()
        self.expect(first.locator("#timer-note")).to_have_text("")
        # Feedback during reveal pauses the shared countdown for everyone.
        first.locator(".ghost-feedback").click()
        panel = first.locator(".feedback-panel")
        self.expect(panel).to_be_visible()
        self.expect(panel.locator(".chip")).to_have_count(5)
        self.expect(first.locator(".timer-bar.paused")).to_be_visible()
        self.expect(first.locator("#timer-note")).to_have_text("You are submitting feedback")
        # The opponent sees the paused banner in zh-CN.
        self.expect(second.locator(".timer-bar.paused")).to_be_visible()
        self.expect(second.locator("#timer-note")).to_have_text("对方正在提交反馈")
        # Checked chips survive several 700ms polling cycles.
        panel.locator(".chip").nth(0).click()
        panel.locator(".chip").nth(3).click()
        first.wait_for_timeout(1600)
        self.expect(panel.locator(".chip").nth(0)).to_have_attribute("aria-pressed", "true")
        self.expect(panel.locator(".chip").nth(3)).to_have_attribute("aria-pressed", "true")
        self.expect(panel).to_be_visible()
        # Submitting releases the pause, attaches the retained recording and
        # starts the green resume buffer.
        panel.locator("[data-feedback-submit]").click()
        self.expect(panel).to_have_count(0)
        self.expect(first.locator(".ghost-feedback")).to_have_text("⚑ Reported (2)")
        self.expect(first.locator(".timer-bar.resuming")).to_be_visible()
        writer = ThreadPoolExecutor(max_workers=1)
        self.addCleanup(writer.shutdown)
        self.assertTrue(
            writer.submit(
                lambda: Feedback.objects.filter(
                    scene="duel", audio_available=True
                ).exists()
            ).result()
        )
        # Both players land on the finished all-rounds review.
        self.expect(first.locator(".round-item")).to_have_count(1)
        self.expect(second.locator(".round-item")).to_have_count(1)
        item = first.locator(".round-item")
        summary = item.locator("summary")
        self.expect(summary).to_contain_text("Round 1")
        self.expect(summary).to_contain_text("Recording retained")
        self.expect(item.locator(".tag.reported")).to_have_text("⚑ 2")
        item.locator("summary").click()
        self.expect(item.locator(".question")).to_be_visible()
        # The already-reported chips are marked as sent; a fresh reason can
        # still be submitted from the accordion.
        item.locator(".ghost-feedback").click()
        panel = first.locator(".feedback-panel")
        self.expect(panel.locator(".chip.sent")).to_have_count(2)
        self.expect(panel.locator(".chip")).to_have_count(5)
        panel.locator(".chip").nth(1).click()
        panel.locator("[data-feedback-submit]").click()
        self.expect(panel).to_have_count(0)
        self.expect(item.locator(".tag.reported")).to_have_text("⚑ 3")
        # The student's accordion has no recording and question-only chips.
        item_b = second.locator(".round-item")
        self.expect(item_b.locator("summary")).to_contain_text("无录音")
        item_b.locator("summary").click()
        item_b.locator(".ghost-feedback").click()
        panel_b = second.locator(".feedback-panel")
        self.expect(panel_b.locator(".chip")).to_have_count(3)
        self.expect(panel_b.locator(".chip.sent")).to_have_count(0)

    def test_duel_two_round_two_player_pause_report_cancel_and_post_match(self):
        duel = Duel.objects.create(
            a=self.admin,
            b=self.student,
            scope=[self.collection.pk],
            size=2,
            mode="invite",
            state="ready",
        )
        Round.objects.create(duel=duel, number=1, target=ensure_default_target(self.item), content=self.content)
        item2 = Item.objects.create(
            collection=self.collection,
            kind="knowledge",
            title="Second",
            text="Ready two",
        )
        Round.objects.create(duel=duel, number=2, target=ensure_default_target(item2), content=self.content)
        self.open_browser()
        first = self.page(self.live_server_url, 1280)
        self.login(first, self.admin)
        self.switch(first, "en")
        second = self.page(self.live_server_url, 1280)
        self.login(second, self.student)
        self.switch(second, "en")
        first.evaluate("id => location.hash = 'room/' + id", duel.pk)
        first.locator("#ready").click()
        # A pause during the ready check is rejected cleanly.
        status = first.evaluate(
            """async (id) => {
              const token = document.cookie
                .split('; ')
                .find((c) => c.startsWith('csrftoken='))
                ?.slice(10) || '';
              const res = await fetch('/api/arena/' + id + '/act', {
                method: 'POST',
                credentials: 'same-origin',
                headers: { 'Content-Type': 'application/json', 'X-CSRFToken': token },
                body: JSON.stringify({ action: 'feedback_pause', number: 1 })
              });
              return res.status;
            }""",
            duel.pk,
        )
        self.assertEqual(status, 409)
        second.evaluate("id => location.hash = 'room/' + id", duel.pk)
        second.locator("#ready").click()

        def shared_seconds(page):
            match = re.search(r"(\d+)s$", page.locator("#clock").inner_text().strip())
            return int(match.group(1)) if match else -1

        # Round 1: Alice records and stops; the earliest graded answer wins
        # the point and the room settles into the reveal. The reveal must
        # settle inside the judge-mock window (grading happens server-side
        # during the upload).
        with patch(
            "arena.ai.judge_audio",
            return_value=(["complete"], {"voice_model": "test", "kind": "knowledge", "judge_mode": "semantic_cloze"}),
        ):
            self.expect(first.locator("#speak")).to_be_visible()
            first.locator("#speak").click()
            self.expect(first.locator("#finish")).to_be_visible()
            first.wait_for_timeout(400)
            first.locator("#finish").click()
            self.expect(first.locator(".timer-bar")).to_be_visible()
        self.expect(second.locator(".timer-bar")).to_be_visible()
        # The normal reveal footer is one muted 16px regular line; the digits
        # inherit the surrounding text style with no separate timer styling.
        self.expect(first.locator("#timer-status")).to_have_text("")
        self.expect(first.locator("#timer-note")).to_have_text("")
        self.expect(first.locator("#clock")).to_have_text(
            re.compile(r"Continuing in [67]s")
        )
        normal = first.locator(".timer-bar").evaluate(
            """el => {
              const clock = el.querySelector('#clock');
              const cs = getComputedStyle(clock);
              const bar = getComputedStyle(el);
              return [cs.fontSize, cs.fontWeight, cs.color,
                      bar.fontSize, bar.fontWeight, bar.color];
            }"""
        )
        self.assertEqual(normal, ["16px", "400", "rgb(81, 96, 86)"] * 2)
        # The footer localizes while keeping the same shared countdown.
        self.switch(second, "zh-CN")
        self.expect(second.locator("#clock")).to_have_text(
            re.compile(r"距离继续还有 [67] 秒")
        )
        self.switch(second, "en")
        # Alice pauses: Bea (not paused) still sees Alice's real shared
        # countdown instead of 0s.
        first.locator(".ghost-feedback").click()
        self.expect(first.locator(".feedback-panel")).to_be_visible()
        self.expect(second.locator(".timer-bar.paused")).to_be_visible()
        self.expect(second.locator("#timer-note")).to_have_text(
            "Opponent is submitting feedback"
        )
        # Feedback-specific states keep their original 0.9rem typography;
        # only the ordinary reveal footer moved to 16px.
        self.assertEqual(
            first.locator(".timer-bar").evaluate("el => getComputedStyle(el).fontSize"),
            "14.4px",
        )
        self.assertGreater(shared_seconds(second), 50)
        # Bea pauses too: both banners show the shared state and both
        # countdowns track the same server clock.
        second.locator(".ghost-feedback").click()
        self.expect(second.locator(".feedback-panel")).to_be_visible()
        for page in (first, second):
            self.expect(page.locator("#timer-note")).to_have_text(
                "Both are submitting feedback"
            )
            self.assertGreater(shared_seconds(page), 50)
        self.assertLessEqual(
            abs(shared_seconds(first) - shared_seconds(second)), 3
        )
        # Alice submits (auto-release); Bea is still paused and then cancels.
        first.locator(".feedback-panel .chip").nth(0).click()
        first.locator("[data-feedback-submit]").click()
        self.expect(first.locator(".feedback-panel")).to_have_count(0)
        self.expect(first.locator(".ghost-feedback")).to_have_text("⚑ Reported (1)")
        self.expect(second.locator("#timer-note")).to_have_text(
            "You are submitting feedback"
        )
        second.locator("[data-feedback-cancel]").click()
        self.expect(second.locator(".feedback-panel")).to_have_count(0)
        self.expect(second.locator(".timer-bar.resuming")).to_be_visible()
        # The 3s buffer moves both players into round 2.
        for page in (first, second):
            self.expect(page.locator(".eyebrow")).to_have_text(
                "Round 2 / 2", timeout=15000
            )
        with patch(
            "arena.ai.judge_audio",
            return_value=(["complete"], {"voice_model": "test", "kind": "knowledge", "judge_mode": "semantic_cloze"}),
        ):
            self.expect(first.locator("#speak")).to_be_visible()
            first.locator("#speak").click()
            self.expect(first.locator("#finish")).to_be_visible()
            first.wait_for_timeout(400)
            first.locator("#finish").click()
            self.expect(first.locator(".timer-bar")).to_be_visible()
        # Round 2's reveal is the known last round: settling copy, same style.
        self.expect(first.locator("#clock")).to_have_text(
            re.compile(r"Settling in [67]s")
        )
        # No further feedback: the reveal expires into the finished review.
        self.expect(first.locator(".round-item")).to_have_count(2, timeout=20000)
        self.expect(second.locator(".round-item")).to_have_count(2)
        rounds = first.locator(".round-item")
        self.expect(rounds.nth(0).locator("summary")).to_contain_text("Round 1")
        self.expect(rounds.nth(1).locator("summary")).to_contain_text("Round 2")
        self.expect(rounds.nth(0).locator(".tag.reported")).to_have_text("⚑ 1")
        self.expect(rounds.nth(1).locator(".tag.reported")).to_have_count(0)
        # Post-match grading report on the earlier round with its verified
        # round-1 WAV; the pending lock engages at request start.
        rounds.nth(0).locator("summary").click()
        self.expect(rounds.nth(0).locator(".question")).to_be_visible()
        rounds.nth(0).locator(".ghost-feedback").click()
        panel = first.locator(".feedback-panel")
        self.expect(panel.locator(".chip")).to_have_count(5)
        panel.locator(".chip").nth(3).click()
        from .feedback import _store_audio as real_store_audio

        def slow_store(*args, **kwargs):
            import time

            time.sleep(1.2)
            return real_store_audio(*args, **kwargs)

        with patch("arena.feedback._store_audio", slow_store):
            panel.locator("[data-feedback-submit]").click()
            self.expect(panel.locator("[data-feedback-submit]")).to_be_disabled()
        self.expect(panel).to_have_count(0)
        self.expect(rounds.nth(0).locator(".tag.reported")).to_have_text("⚑ 2")
        # Reopening the finished drawer: a fresh reason enables Submit again
        # (the success path must clear the pending lock).
        rounds.nth(0).locator(".ghost-feedback").click()
        panel = first.locator(".feedback-panel")
        self.expect(panel.locator(".chip.sent")).to_have_count(2)
        panel.locator(".chip").nth(4).click()
        self.expect(panel.locator("[data-feedback-submit]")).to_be_enabled()
        # A failed attempt keeps the drawer, selection and retry available.
        from .common import Problem

        with patch(
            "arena.feedback._store_audio", side_effect=Problem("Audio check failed.")
        ):
            panel.locator("[data-feedback-submit]").click()
            self.expect(first.locator("#notice")).to_contain_text(
                "Audio check failed."
            )
        self.expect(panel).to_have_count(1)
        self.expect(panel.locator("[data-feedback-submit]")).to_be_enabled()
        panel.locator("[data-feedback-submit]").click()
        self.expect(panel).to_have_count(0)
        self.expect(rounds.nth(0).locator(".tag.reported")).to_have_text("⚑ 3")
        # Round 2 has its own independent reported count for the student
        # (who never recorded, so only question chips are offered).
        rounds_b = second.locator(".round-item")
        self.expect(rounds_b.nth(1).locator(".tag.reported")).to_have_count(0)
        rounds_b.nth(1).locator("summary").click()
        rounds_b.nth(1).locator(".ghost-feedback").click()
        panel_b = second.locator(".feedback-panel")
        self.expect(panel_b.locator(".chip")).to_have_count(3)
        panel_b.locator(".chip").nth(1).click()
        panel_b.locator("[data-feedback-submit]").click()
        self.expect(panel_b).to_have_count(0)
        self.expect(rounds_b.nth(1).locator(".tag.reported")).to_have_text("⚑ 1")
        self.expect(rounds.nth(1).locator(".tag.reported")).to_have_count(0)

    def test_duel_waiting_resumption_shortened_review_and_mobile_layout(self):
        # Issue #36: duels start immediately with all cards snapshotted; if a
        # legacy match has a missing round, reveal expiry settles cleanly on
        # the played rounds without hanging in waiting.
        items = [self.item]
        for i in range(3):
            item = Item.objects.create(
                collection=self.collection, kind="knowledge", text=f"Extra {i}"
            )
            Card.objects.create(target=ensure_default_target(item), content=self.content)
            items.append(item)
        duel = Duel.objects.create(
            a=self.admin,
            b=self.student,
            scope=[self.collection.pk],
            size=4,
            mode="invite",
            state="ready",
            clock=timezone.now() + timedelta(minutes=5),
        )
        for number, item in enumerate(items, 1):
            Round.objects.create(
                duel=duel,
                number=number,
                target=ensure_default_target(item),
                content=self.content if number <= 3 else None,
            )
        writer = ThreadPoolExecutor(max_workers=1)
        self.addCleanup(writer.shutdown)

        def write(fn):
            def call():
                for _ in range(60):
                    try:
                        with transaction.atomic():
                            return fn()
                    except OperationalError:
                        time.sleep(0.05)
                raise OperationalError("database remained locked")

            return writer.submit(call).result()

        def expire(seconds_ago):
            write(
                lambda: Duel.objects.filter(pk=duel.pk).update(
                    clock=timezone.now() - timedelta(seconds=seconds_ago)
                )
            )

        self.open_browser()
        first = self.page(self.live_server_url, 320)
        self.login(first, self.admin)
        second = self.page(self.live_server_url, 1280)
        self.login(second, self.student)
        self.switch(second, "en")
        first.evaluate("id => location.hash = 'room/' + id", duel.pk)
        second.evaluate("id => location.hash = 'room/' + id", duel.pk)
        self.expect(first.locator("#ready")).to_be_visible()
        first.locator("#ready").click()
        self.expect(second.locator("#ready")).to_be_visible()
        second.locator("#ready").click()
        self.expect(first.locator(".study-card h2")).to_have_text("即将开始")
        self.expect(second.locator(".study-card h2")).to_have_text("Get ready")

        # Round 1 answer window opens, then lapses into reveal.
        expire(1)
        self.expect(first.locator("#speak")).to_be_visible()
        self.expect(second.locator(".question")).to_be_visible()
        expire(31)
        self.expect(first.locator(".timer-bar")).to_be_visible()
        self.expect(first.locator(".eyebrow")).to_have_text("第 1 题，共 4 题")
        # Feedback drawer pause and resume buffer still work during reveal.
        first.locator(".ghost-feedback").click()
        self.expect(first.locator(".feedback-panel")).to_be_visible()
        first.locator("[data-feedback-cancel]").click()
        self.expect(first.locator(".feedback-panel")).to_have_count(0)
        self.expect(first.locator(".timer-bar.resuming")).to_be_visible()
        # Round 2 and round 3 play immediately at each reveal expiry.
        expire(1)
        self.expect(second.locator(".eyebrow")).to_have_text("Round 2 / 4")
        self.expect(second.locator("#speak")).to_be_visible()
        expire(31)
        self.expect(first.locator(".timer-bar")).to_be_visible()
        self.expect(first.locator(".eyebrow")).to_have_text("第 2 题，共 4 题")
        expire(1)
        self.expect(first.locator(".eyebrow")).to_have_text("第 3 题，共 4 题")
        self.expect(second.locator(".eyebrow")).to_have_text("Round 3 / 4")
        self.assertLessEqual(first.evaluate("document.documentElement.scrollWidth"), 320)
        # Round 3 lapses into its reveal, then settles cleanly on 3 played rounds.
        expire(31)
        self.expect(first.locator(".timer-bar")).to_be_visible()
        expire(1)
        self.expect(first.locator(".round-item")).to_have_count(3)
        self.expect(second.locator(".round-item")).to_have_count(3)
        self.expect(first.locator("h2")).to_have_text("本场平局")
        self.switch(first, "en")
        self.expect(first.locator("h2")).to_have_text("Match tied")
        self.expect(first.locator(".study-card .muted")).to_contain_text(
            "Planned 4 questions; 1 failed to generate, so the match settled on the 3 played."
        )
        self.switch(second, "zh-CN")
        self.expect(second.locator(".study-card .muted")).to_contain_text(
            "原定 4 题，1 题生成失败，本场按实际完成的 3 题结算。"
        )
        summaries = second.locator(".round-item summary")
        self.expect(summaries.nth(0)).to_contain_text("第 1 题")
        self.expect(summaries.nth(1)).to_contain_text("第 2 题")
        self.expect(summaries.nth(2)).to_contain_text("第 3 题")
        self.assertLessEqual(first.evaluate("document.documentElement.scrollWidth"), 320)
        self.assertLessEqual(second.evaluate("document.documentElement.scrollWidth"), 1280)

    def test_duel_late_cancel_reply_cannot_replace_finished_room(self):
        duel = Duel.objects.create(
            a=self.admin,
            b=self.student,
            scope=[self.collection.pk],
            size=1,
            mode="invite",
            state="ready",
        )
        Round.objects.create(duel=duel, number=1, target=ensure_default_target(self.item), content=self.content)
        self.open_browser()
        first = self.page(self.live_server_url, 1280)
        self.login(first, self.admin)
        self.switch(first, "en")
        second = self.page(self.live_server_url, 1280)
        self.login(second, self.student)
        self.switch(second, "en")
        for page in (first, second):
            page.evaluate("id => location.hash = 'room/' + id", duel.pk)
            page.locator("#ready").click()
        with patch(
            "arena.ai.judge_audio",
            return_value=(["complete"], {"voice_model": "test", "kind": "knowledge", "judge_mode": "semantic_cloze"}),
        ):
            self.expect(first.locator("#speak")).to_be_visible()
            first.locator("#speak").click()
            self.expect(first.locator("#finish")).to_be_visible()
            first.wait_for_timeout(400)
            first.locator("#finish").click()
            self.expect(first.locator(".timer-bar")).to_be_visible()
        self.expect(second.locator(".timer-bar")).to_be_visible()
        # Hold Bea's successful resume reply while the polls finish the match;
        # delivering the stale snapshot afterwards must not undo the room.
        def hold_resume(route):
            if "feedback_resume" in (route.request.post_data or ""):
                fetched = route.fetch()
                time.sleep(4.5)
                route.fulfill(response=fetched)
            else:
                route.continue_()

        second.locator(".ghost-feedback").click()
        self.expect(second.locator(".feedback-panel")).to_be_visible()
        second.route("**/api/arena/*/act", hold_resume)
        self.addCleanup(lambda: second.unroute("**/api/arena/*/act"))
        second.locator("[data-feedback-cancel]").click()
        self.expect(first.locator(".round-item")).to_have_count(1, timeout=20000)
        self.expect(second.locator(".round-item")).to_have_count(1)
        # The held reply has landed by now; the finished room stayed put.
        second.wait_for_timeout(800)
        self.expect(second.locator(".round-item")).to_have_count(1)
        self.assertEqual(second.locator(".timer-bar").count(), 0)
        self.assertNotIn("Resuming", second.locator("main").inner_text())

    def test_duel_pause_reply_after_poll_still_opens_drawer(self):
        duel = Duel.objects.create(
            a=self.admin,
            b=self.student,
            scope=[self.collection.pk],
            size=1,
            mode="invite",
            state="ready",
        )
        Round.objects.create(duel=duel, number=1, target=ensure_default_target(self.item), content=self.content)
        self.open_browser()
        first = self.page(self.live_server_url, 1280)
        self.login(first, self.admin)
        self.switch(first, "en")
        second = self.page(self.live_server_url, 1280)
        self.login(second, self.student)
        self.switch(second, "en")
        for page in (first, second):
            page.evaluate("id => location.hash = 'room/' + id", duel.pk)
            page.locator("#ready").click()
        with patch(
            "arena.ai.judge_audio",
            return_value=(["complete"], {"voice_model": "test", "kind": "knowledge", "judge_mode": "semantic_cloze"}),
        ):
            self.expect(first.locator("#speak")).to_be_visible()
            first.locator("#speak").click()
            self.expect(first.locator("#finish")).to_be_visible()
            first.wait_for_timeout(400)
            first.locator("#finish").click()
            self.expect(first.locator(".timer-bar")).to_be_visible()
        self.expect(second.locator(".timer-bar")).to_be_visible()
        # Hold Bea's successful pause reply while a poll applies the committed
        # pause first; the accepted click must still open the drawer.
        parked_pause = []
        pause_armed = {"on": True}

        def park_pause(route):
            if (
                not pause_armed["on"]
                or "feedback_pause" not in (route.request.post_data or "")
            ):
                route.continue_()
                return
            pause_armed["on"] = False
            parked_pause.append((route, route.fetch()))

        second.route("**/api/arena/*/act", park_pause)
        self.addCleanup(lambda: second.unroute("**/api/arena/*/act"))
        second.locator(".ghost-feedback").click()
        deadline = time.time() + 5
        while not parked_pause and time.time() < deadline:
            second.wait_for_timeout(50)
        self.assertTrue(parked_pause, "the pause reply was never captured")
        # A poll delivered the committed pause while the reply was held.
        self.expect(second.locator("#timer-note")).to_have_text(
            "You are submitting feedback"
        )
        # Hold every further read so the drawer can only open from the reply
        # itself reconciling with the already-confirming snapshot.
        held_reads = []

        def hold_reads(route):
            held_reads.append((route, route.fetch()))

        second.route("**/api/arena/*", hold_reads)
        self.addCleanup(lambda: second.unroute("**/api/arena/*"))
        parked_pause[0][0].fulfill(response=parked_pause[0][1])
        # The confirmed, still-current pause opens the drawer anyway.
        self.expect(second.locator(".feedback-panel")).to_be_visible()
        self.expect(second.locator("[data-feedback-cancel]")).to_be_visible()

    def test_duel_prior_round_report_reply_cannot_touch_next_drawer(self):
        duel = Duel.objects.create(
            a=self.admin,
            b=self.student,
            scope=[self.collection.pk],
            size=2,
            mode="invite",
            state="ready",
        )
        Round.objects.create(duel=duel, number=1, target=ensure_default_target(self.item), content=self.content)
        item2 = Item.objects.create(
            collection=self.collection,
            kind="knowledge",
            title="Second",
            text="Ready two",
        )
        Round.objects.create(duel=duel, number=2, target=ensure_default_target(item2), content=self.content)
        self.open_browser()
        first = self.page(self.live_server_url, 1280)
        self.login(first, self.admin)
        self.switch(first, "en")
        second = self.page(self.live_server_url, 1280)
        self.login(second, self.student)
        self.switch(second, "en")
        for page in (first, second):
            page.evaluate("id => location.hash = 'room/' + id", duel.pk)
            page.locator("#ready").click()
        with patch(
            "arena.ai.judge_audio",
            return_value=(["complete"], {"voice_model": "test", "kind": "knowledge", "judge_mode": "semantic_cloze"}),
        ):
            self.expect(first.locator("#speak")).to_be_visible()
            first.locator("#speak").click()
            self.expect(first.locator("#finish")).to_be_visible()
            first.wait_for_timeout(400)
            first.locator("#finish").click()
            self.expect(first.locator(".timer-bar")).to_be_visible()
        self.expect(second.locator(".timer-bar")).to_be_visible()
        # Bea pauses round 1 and reports; the successful reply is parked after
        # the server commits it (the commit releases her pause in the same
        # transaction and the match moves on while the reply is held).
        second.locator(".ghost-feedback").click()
        self.expect(second.locator(".feedback-panel")).to_be_visible()
        parked_report = []
        report_armed = {"on": True}

        def park_report(route):
            if not report_armed["on"]:
                route.continue_()
                return
            report_armed["on"] = False
            parked_report.append((route, route.fetch()))

        second.route("**/api/feedback", park_report)
        self.addCleanup(lambda: second.unroute("**/api/feedback"))
        second.locator(".feedback-panel .chip").nth(0).click()
        second.locator("[data-feedback-submit]").click()
        deadline = time.time() + 5
        while not parked_report and time.time() < deadline:
            second.wait_for_timeout(50)
        self.assertTrue(parked_report, "the report reply was never captured")
        self.expect(second.locator(".eyebrow")).to_have_text("Round 2 / 2", timeout=20000)
        # Bea pauses round 2 and checks a chip in the new drawer.
        second.locator(".ghost-feedback").click()
        self.expect(second.locator(".feedback-panel")).to_be_visible()
        second.locator(".feedback-panel .chip").nth(0).click()
        # Delivering the old round-1 reply must not close the round-2 drawer,
        # clear its selection, or drop its pause.
        parked_report[0][0].fulfill(response=parked_report[0][1])
        self.expect(second.locator(".feedback-panel")).to_be_visible()
        self.assertEqual(
            second.locator(".feedback-panel .chip")
            .nth(0)
            .get_attribute("aria-pressed"),
            "true",
        )
        self.expect(second.locator("#timer-note")).to_have_text(
            "You are submitting feedback"
        )

    def test_duel_detached_pause_error_is_silent_after_leaving(self):
        duel = Duel.objects.create(
            a=self.admin,
            b=self.student,
            scope=[self.collection.pk],
            size=1,
            mode="invite",
            state="ready",
        )
        Round.objects.create(duel=duel, number=1, target=ensure_default_target(self.item), content=self.content)
        self.open_browser()
        first = self.page(self.live_server_url, 1280)
        self.login(first, self.admin)
        self.switch(first, "en")
        second = self.page(self.live_server_url, 1280)
        self.login(second, self.student)
        self.switch(second, "en")
        for page in (first, second):
            page.evaluate("id => location.hash = 'room/' + id", duel.pk)
            page.locator("#ready").click()
        with patch(
            "arena.ai.judge_audio",
            return_value=(["complete"], {"voice_model": "test", "kind": "knowledge", "judge_mode": "semantic_cloze"}),
        ):
            self.expect(first.locator("#speak")).to_be_visible()
            first.locator("#speak").click()
            self.expect(first.locator("#finish")).to_be_visible()
            first.wait_for_timeout(400)
            first.locator("#finish").click()
            self.expect(first.locator(".timer-bar")).to_be_visible()
        self.expect(second.locator(".timer-bar")).to_be_visible()
        # Exhaust both pause budgets so the next pause is rejected with 409.
        from .duels import PAUSE_MS

        def exhaust():
            Duel.objects.filter(pk=duel.pk).update(
                pause_a_used_ms=PAUSE_MS, pause_b_used_ms=PAUSE_MS
            )

        writer = ThreadPoolExecutor(max_workers=1)
        self.addCleanup(writer.shutdown)
        writer.submit(exhaust).result()
        # Hold the rejecting reply, leave the room, then deliver it: the
        # detached failure must not surface a notice over the lobby.
        parked_pause = []
        pause_armed = {"on": True}

        def park_pause(route):
            if (
                not pause_armed["on"]
                or "feedback_pause" not in (route.request.post_data or "")
            ):
                route.continue_()
                return
            pause_armed["on"] = False
            parked_pause.append((route, route.fetch()))

        second.route("**/api/arena/*/act", park_pause)
        self.addCleanup(lambda: second.unroute("**/api/arena/*/act"))
        second.locator(".ghost-feedback").click()
        deadline = time.time() + 5
        while not parked_pause and time.time() < deadline:
            second.wait_for_timeout(50)
        self.assertTrue(parked_pause, "the rejected pause reply was never captured")
        second.evaluate("location.hash = '#arena'")
        self.expect(second.locator("h1")).to_have_text("Duel arena")
        parked_pause[0][0].fulfill(response=parked_pause[0][1])
        self.expect(second.locator("#notice")).to_be_hidden()

    def test_duel_finished_reports_acknowledge_without_room_read(self):
        duel = Duel.objects.create(
            a=self.admin,
            b=self.student,
            scope=[self.collection.pk],
            size=2,
            mode="invite",
            state="ready",
        )
        Round.objects.create(duel=duel, number=1, target=ensure_default_target(self.item), content=self.content)
        item2 = Item.objects.create(
            collection=self.collection,
            kind="knowledge",
            title="Second",
            text="Ready two",
        )
        Round.objects.create(duel=duel, number=2, target=ensure_default_target(item2), content=self.content)
        self.open_browser()
        first = self.page(self.live_server_url, 1280)
        self.login(first, self.admin)
        self.switch(first, "en")
        second = self.page(self.live_server_url, 1280)
        self.login(second, self.student)
        self.switch(second, "en")
        for page in (first, second):
            page.evaluate("id => location.hash = 'room/' + id", duel.pk)
            page.locator("#ready").click()
        with patch(
            "arena.ai.judge_audio",
            return_value=(["complete"], {"voice_model": "test", "kind": "knowledge", "judge_mode": "semantic_cloze"}),
        ):
            self.expect(first.locator("#speak")).to_be_visible()
            first.locator("#speak").click()
            self.expect(first.locator("#finish")).to_be_visible()
            first.wait_for_timeout(400)
            first.locator("#finish").click()
            self.expect(first.locator(".timer-bar")).to_be_visible()
        self.expect(second.locator(".timer-bar")).to_be_visible()
        # No reveal feedback: the reveal expires into round 2.
        self.expect(second.locator(".eyebrow")).to_have_text("Round 2 / 2", timeout=30000)
        with patch(
            "arena.ai.judge_audio",
            return_value=(["complete"], {"voice_model": "test", "kind": "knowledge", "judge_mode": "semantic_cloze"}),
        ):
            self.expect(first.locator("#speak")).to_be_visible()
            first.locator("#speak").click()
            self.expect(first.locator("#finish")).to_be_visible()
            first.wait_for_timeout(400)
            first.locator("#finish").click()
            self.expect(first.locator(".timer-bar")).to_be_visible()
        self.expect(second.locator(".timer-bar")).to_be_visible()
        self.expect(second.locator(".round-item")).to_have_count(2, timeout=30000)
        # Each finished report must acknowledge immediately from its own POST
        # result: no full-room read may follow it (an older snapshot could
        # erase another confirmed report).
        room_gets = []
        second.on(
            "request",
            lambda r: room_gets.append(r.url)
            if r.method == "GET" and r.url.endswith(f"/api/arena/{duel.pk}")
            else None,
        )
        rounds_b = second.locator(".round-item")
        rounds_b.nth(0).locator("summary").click()
        rounds_b.nth(0).locator(".ghost-feedback").click()
        panel = second.locator(".feedback-panel")
        self.expect(panel).to_be_visible()
        panel.locator(".chip").nth(0).click()
        with second.expect_response(
            lambda r: r.request.method == "POST" and r.url.endswith("/api/feedback")
        ):
            panel.locator("[data-feedback-submit]").click()
        self.expect(panel).to_have_count(0)
        self.expect(rounds_b.nth(0).locator(".tag.reported")).to_have_text("⚑ 1")
        rounds_b.nth(1).locator("summary").click()
        rounds_b.nth(1).locator(".ghost-feedback").click()
        panel = second.locator(".feedback-panel")
        self.expect(panel).to_be_visible()
        panel.locator(".chip").nth(0).click()
        with second.expect_response(
            lambda r: r.request.method == "POST" and r.url.endswith("/api/feedback")
        ):
            panel.locator("[data-feedback-submit]").click()
        self.expect(panel).to_have_count(0)
        self.expect(rounds_b.nth(1).locator(".tag.reported")).to_have_text("⚑ 1")
        self.assertEqual(room_gets, [])

    def test_duel_report_ack_survives_older_room_snapshot(self):
        # A settled reveal fixture keeps the focus on the acknowledgement
        # ordering; the real report commit, older poll and badge assertions
        # below are unchanged.
        duel = Duel.objects.create(
            a=self.admin,
            b=self.student,
            scope=[self.collection.pk],
            size=1,
            mode="invite",
            state="reveal",
            ready_a=True,
            ready_b=True,
            number=1,
            clock=timezone.now() + timedelta(seconds=30),
        )
        Round.objects.create(
            duel=duel,
            number=1,
            target=ensure_default_target(self.item),
            content=self.content,
            outcome="no_point",
        )
        self.open_browser()
        second = self.page(self.live_server_url, 1280)
        self.login(second, self.student)
        self.switch(second, "en")
        second.evaluate("id => location.hash = 'room/' + id", duel.pk)
        self.expect(second.locator(".ghost-feedback")).to_be_visible()
        second.locator(".ghost-feedback").click()
        self.expect(second.locator(".feedback-panel")).to_be_visible()
        # Park a poll snapshot built BEFORE the report commits, then park the
        # successful report reply itself. The parked poll holds the reading
        # lock, so no newer room read can start in between.
        parked_polls = []
        poll_armed = {"on": True}

        def park_room(route):
            if not poll_armed["on"] or route.request.method != "GET":
                route.continue_()
                return
            poll_armed["on"] = False
            parked_polls.append((route, route.fetch()))

        second.route("**/api/arena/*", park_room)
        self.addCleanup(lambda: second.unroute("**/api/arena/*"))
        deadline = time.time() + 5
        while not parked_polls and time.time() < deadline:
            second.wait_for_timeout(50)
        self.assertTrue(parked_polls, "no poll snapshot was captured")
        parked_report = []
        report_armed = {"on": True}

        def park_report(route):
            if not report_armed["on"]:
                route.continue_()
                return
            report_armed["on"] = False
            parked_report.append((route, route.fetch()))

        second.route("**/api/feedback", park_report)
        self.addCleanup(lambda: second.unroute("**/api/feedback"))
        second.locator(".feedback-panel .chip").nth(0).click()
        second.locator("[data-feedback-submit]").click()
        deadline = time.time() + 5
        while not parked_report and time.time() < deadline:
            second.wait_for_timeout(50)
        self.assertTrue(parked_report, "the report reply was never captured")
        # Deliver the acknowledgement: the drawer closes and the local merge
        # paints the reported tag immediately.
        parked_report[0][0].fulfill(response=parked_report[0][1])
        self.expect(second.locator(".feedback-panel")).to_have_count(0)
        self.expect(second.locator(".ghost-feedback")).to_have_text("⚑ Reported (1)")
        # Deliver the older snapshot: acknowledged reasons must survive it.
        parked_polls[0][0].fulfill(response=parked_polls[0][1])
        self.expect(second.locator(".ghost-feedback")).to_have_text("⚑ Reported (1)")
        self.expect(second.locator(".feedback-panel")).to_have_count(0)

    def settled_two_round_pause_held(self):
        # Shared setup for the expiry-notice tests: a settled two-round duel
        # parked in round 1's reveal, viewed by side b, with the first pause
        # POST held in transit at the route. Each test owns its advance and
        # delivery assertions.
        duel = Duel.objects.create(
            a=self.admin,
            b=self.student,
            scope=[self.collection.pk],
            size=2,
            mode="invite",
            state="reveal",
            ready_a=True,
            ready_b=True,
            number=1,
            clock=timezone.now() + timedelta(seconds=30),
        )
        Round.objects.create(
            duel=duel,
            number=1,
            target=ensure_default_target(self.item),
            content=self.content,
            outcome="no_point",
        )
        next_item = Item.objects.create(
            collection=self.collection, kind="knowledge", title="Greeting", text="Hi"
        )
        next_content = {
            "prompt": "Say ___ aloud.",
            "answers": ["Hi"],
            "explanation": "Greeting",
        }
        Round.objects.create(duel=duel, number=2, target=ensure_default_target(next_item), content=next_content)
        self.open_browser()
        second = self.page(self.live_server_url, 1280)
        self.login(second, self.student)
        self.switch(second, "en")
        second.evaluate("id => location.hash = 'room/' + id", duel.pk)
        self.expect(second.locator(".ghost-feedback")).to_be_visible()
        held_pause = []
        pause_held = {"on": True}

        def hold_pause(route):
            if "feedback_pause" not in (route.request.post_data or ""):
                route.continue_()
                return
            if pause_held["on"]:
                pause_held["on"] = False
                held_pause.append(route)
                return
            route.continue_()

        second.route("**/api/arena/*/act", hold_pause)
        self.addCleanup(lambda: second.unroute("**/api/arena/*/act"))
        second.locator(".ghost-feedback").click()
        deadline = time.time() + 5
        while not held_pause and time.time() < deadline:
            second.wait_for_timeout(50)
        self.assertTrue(held_pause, "the round-1 pause POST was never captured")
        return second, duel, held_pause[0]

    def deliver_held_pause_refusal(self, route):
        # The forwarded pause must really be refused before it is delivered:
        # the round has advanced or finished, so Django answers 409.
        response = route.fetch()
        self.assertEqual(response.status, 409)
        route.fulfill(response=response)

    def test_duel_pause_refusal_after_advance_still_notifies(self):
        # A poll may advance the duel while a click's pause POST is still in
        # flight: the drawer intent retires with its reveal, but the latest
        # click's real refusal must still reach the player.
        second, duel, held = self.settled_two_round_pause_held()
        self.expect(second.locator("#notice")).to_be_hidden()
        # Park the next poll unforwarded so the DB flip cannot race a live
        # GET, then flip the clock and deliver: the read runs the real
        # advance and paints round 2.
        parked_polls = []
        park_armed = {"on": True}

        def park_room(route):
            if not park_armed["on"] or route.request.method != "GET":
                route.continue_()
                return
            park_armed["on"] = False
            parked_polls.append(route)

        second.route("**/api/arena/*", park_room)
        self.addCleanup(lambda: second.unroute("**/api/arena/*"))
        deadline = time.time() + 5
        while not parked_polls and time.time() < deadline:
            second.wait_for_timeout(50)
        self.assertTrue(parked_polls, "no poll was captured")
        writer = ThreadPoolExecutor(max_workers=1)
        self.addCleanup(writer.shutdown)
        writer.submit(
            lambda: Duel.objects.filter(pk=duel.pk).update(
                clock=timezone.now() - timedelta(seconds=1)
            )
        ).result()
        parked_polls[0].fulfill(response=parked_polls[0].fetch())
        self.expect(second.locator(".eyebrow")).to_have_text("Round 2 / 2")
        self.assertEqual(second.locator(".feedback-panel").count(), 0)
        # Deliver the held POST: the real 409 must still notify the player.
        self.deliver_held_pause_refusal(held)
        self.expect(second.locator("#notice")).to_have_text(
            "Feedback is available after the match ends."
        )
        self.assertEqual(second.locator(".feedback-panel").count(), 0)

    def test_duel_pause_refusal_stays_silent_after_navigation(self):
        # Navigation away detaches the click: its real refusal must stay
        # silent even when it is delivered after the room is gone.
        second, duel, held = self.settled_two_round_pause_held()
        # Advance for real so the forwarded POST gets a real 409, then leave
        # the room before delivering it.
        parked_polls = []
        park_armed = {"on": True}

        def park_room(route):
            if not park_armed["on"] or route.request.method != "GET":
                route.continue_()
                return
            park_armed["on"] = False
            parked_polls.append(route)

        second.route("**/api/arena/*", park_room)
        self.addCleanup(lambda: second.unroute("**/api/arena/*"))
        deadline = time.time() + 5
        while not parked_polls and time.time() < deadline:
            second.wait_for_timeout(50)
        self.assertTrue(parked_polls, "no poll was captured")
        writer = ThreadPoolExecutor(max_workers=1)
        self.addCleanup(writer.shutdown)
        writer.submit(
            lambda: Duel.objects.filter(pk=duel.pk).update(
                clock=timezone.now() - timedelta(seconds=1)
            )
        ).result()
        parked_polls[0].fulfill(response=parked_polls[0].fetch())
        self.expect(second.locator(".eyebrow")).to_have_text("Round 2 / 2")
        second.evaluate("location.hash = ''")
        second.wait_for_timeout(300)
        self.deliver_held_pause_refusal(held)
        second.wait_for_timeout(500)
        self.assertFalse(second.locator("#notice").is_visible())

    def test_duel_stale_refusal_cannot_replace_newer_round_success(self):
        # A superseded catch must neither notify nor refresh: an old reveal
        # click's refusal cannot replace the success notice of a newer
        # round's report.
        second, duel, held = self.settled_two_round_pause_held()
        # Advance for real, twice: into round 2's playing state, then into
        # its reveal.
        writer = ThreadPoolExecutor(max_workers=1)
        self.addCleanup(writer.shutdown)
        parked_polls = []
        park_armed = {"on": True}

        def park_room(route):
            if not park_armed["on"] or route.request.method != "GET":
                route.continue_()
                return
            park_armed["on"] = False
            parked_polls.append(route)

        second.route("**/api/arena/*", park_room)
        self.addCleanup(lambda: second.unroute("**/api/arena/*"))
        deadline = time.time() + 5
        while not parked_polls and time.time() < deadline:
            second.wait_for_timeout(50)
        self.assertTrue(parked_polls, "no poll was captured")
        writer.submit(
            lambda: Duel.objects.filter(pk=duel.pk).update(
                clock=timezone.now() - timedelta(seconds=1)
            )
        ).result()
        parked_polls[0].fulfill(response=parked_polls[0].fetch())
        self.expect(second.locator(".eyebrow")).to_have_text("Round 2 / 2")
        park_armed["on"] = True
        deadline = time.time() + 5
        while len(parked_polls) < 2 and time.time() < deadline:
            second.wait_for_timeout(50)
        self.assertGreaterEqual(len(parked_polls), 2, "no second poll was captured")
        writer.submit(
            lambda: (
                Round.objects.filter(duel=duel, number=2).update(outcome="no_point"),
                Duel.objects.filter(pk=duel.pk).update(
                    state="reveal", clock=timezone.now() + timedelta(seconds=30)
                ),
            )
        ).result()
        parked_polls[1].fulfill(response=parked_polls[1].fetch())
        self.expect(second.locator(".ghost-feedback")).to_be_enabled()
        # Round 2 pauses with its own click and reports successfully.
        second.locator(".ghost-feedback").click()
        self.expect(second.locator(".feedback-panel")).to_be_visible()
        self.press_chip(second, "too_many_blanks")
        second.locator("[data-feedback-submit]").click()
        self.expect(second.locator(".feedback-panel")).to_have_count(0)
        self.expect(second.locator(".ghost-feedback")).to_have_text("⚑ Reported (1)")
        self.expect(second.locator("#notice")).to_have_text("Feedback submitted")
        # Deliver the old round-1 refusal: the newer success must survive.
        self.deliver_held_pause_refusal(held)
        self.expect(second.locator("#notice")).to_have_text("Feedback submitted")
        self.expect(second.locator(".ghost-feedback")).to_have_text("⚑ Reported (1)")
        self.assertEqual(second.locator(".feedback-panel").count(), 0)

    def test_duel_stale_refusal_cannot_replace_finished_report(self):
        # The same guard on the finished path: the old refusal must not
        # replace the finished report's success, and the superseded catch
        # must not fire the room GET the finished flow avoids.
        second, duel, held = self.settled_two_round_pause_held()
        # One real advance past both rounds lands the duel on the finished
        # screen.
        writer = ThreadPoolExecutor(max_workers=1)
        self.addCleanup(writer.shutdown)
        parked_polls = []
        park_armed = {"on": True}

        def park_room(route):
            if not park_armed["on"] or route.request.method != "GET":
                route.continue_()
                return
            park_armed["on"] = False
            parked_polls.append(route)

        second.route("**/api/arena/*", park_room)
        self.addCleanup(lambda: second.unroute("**/api/arena/*"))
        deadline = time.time() + 5
        while not parked_polls and time.time() < deadline:
            second.wait_for_timeout(50)
        self.assertTrue(parked_polls, "no poll was captured")
        writer.submit(
            lambda: Duel.objects.filter(pk=duel.pk).update(
                clock=timezone.now() - timedelta(seconds=1000)
            )
        ).result()
        parked_polls[0].fulfill(response=parked_polls[0].fetch())
        round_item = second.locator(".round-item[data-number='1']")
        self.expect(round_item.locator(".ghost-feedback")).to_be_hidden()
        # The finished report succeeds with zero room GETs by design.
        round_item.locator("summary").click()
        round_item.locator(".ghost-feedback").click()
        self.expect(second.locator(".feedback-panel")).to_be_visible()
        self.press_chip(second, "too_many_blanks")
        second.locator("[data-feedback-submit]").click()
        self.expect(second.locator(".feedback-panel")).to_have_count(0)
        self.expect(round_item.locator(".ghost-feedback")).to_have_text("⚑ Reported (1)")
        self.expect(second.locator("#notice")).to_have_text("Feedback submitted")
        # Deliver the old reveal refusal: the finished success must survive
        # and the superseded catch must not fire a room refresh.
        room_gets = []

        def count_room(route):
            room_gets.append(route)
            route.continue_()

        second.route("**/api/arena/*", count_room)
        self.addCleanup(lambda: second.unroute("**/api/arena/*"))
        self.deliver_held_pause_refusal(held)
        self.expect(second.locator("#notice")).to_have_text("Feedback submitted")
        self.expect(round_item.locator(".ghost-feedback")).to_have_text("⚑ Reported (1)")
        self.assertEqual(second.locator(".feedback-panel").count(), 0)
        second.wait_for_timeout(500)
        self.assertEqual(
            len(room_gets), 0, "the superseded catch fired a room refresh"
        )

    def test_duel_advance_retires_resume_lock_for_next_reveal(self):
        # Cancel's lock ends with its reveal: after an advance, the next
        # reveal can pause before the old resume reply arrives, and that old
        # reply must not clear the replacement's controls.
        duel = Duel.objects.create(
            a=self.admin,
            b=self.student,
            scope=[self.collection.pk],
            size=2,
            mode="invite",
            state="reveal",
            ready_a=True,
            ready_b=True,
            number=1,
            clock=timezone.now() + timedelta(seconds=30),
        )
        Round.objects.create(
            duel=duel,
            number=1,
            target=ensure_default_target(self.item),
            content=self.content,
            outcome="no_point",
        )
        next_item = Item.objects.create(
            collection=self.collection, kind="knowledge", title="Greeting", text="Hi"
        )
        next_content = {
            "prompt": "Say ___ aloud.",
            "answers": ["Hi"],
            "explanation": "Greeting",
        }
        Round.objects.create(
            duel=duel, number=2, target=ensure_default_target(next_item), content=next_content
        )
        self.open_browser()
        second = self.page(self.live_server_url, 1280)
        self.login(second, self.student)
        self.switch(second, "en")
        second.evaluate("id => location.hash = 'room/' + id", duel.pk)
        self.expect(second.locator(".ghost-feedback")).to_be_visible()
        held_resumes = []

        def hold_resume(route):
            if "feedback_resume" not in (route.request.post_data or ""):
                route.continue_()
                return
            held_resumes.append((route, route.fetch()))

        second.route("**/api/arena/*/act", hold_resume)
        self.addCleanup(lambda: second.unroute("**/api/arena/*/act"))
        # Round 1: a legitimate open, then a Cancel whose committed resume
        # reply is held in transit.
        second.locator(".ghost-feedback").click()
        self.expect(second.locator(".feedback-panel")).to_be_visible()
        second.locator("[data-feedback-cancel]").click()
        self.expect(second.locator(".feedback-panel")).to_have_count(0)
        deadline = time.time() + 5
        while len(held_resumes) < 1 and time.time() < deadline:
            second.wait_for_timeout(50)
        self.assertEqual(len(held_resumes), 1, "the round-1 resume was never captured")
        self.expect(second.locator(".ghost-feedback")).to_be_disabled()
        # A real poll advances the duel: park it unforwarded, flip the clock,
        # then deliver so the read runs the real advance.
        parked_polls = []
        park_armed = {"on": True}

        def park_room(route):
            if not park_armed["on"] or route.request.method != "GET":
                route.continue_()
                return
            park_armed["on"] = False
            parked_polls.append(route)

        second.route("**/api/arena/*", park_room)
        self.addCleanup(lambda: second.unroute("**/api/arena/*"))
        deadline = time.time() + 5
        while not parked_polls and time.time() < deadline:
            second.wait_for_timeout(50)
        self.assertTrue(parked_polls, "no poll was captured")
        writer = ThreadPoolExecutor(max_workers=1)
        self.addCleanup(writer.shutdown)
        writer.submit(
            lambda: Duel.objects.filter(pk=duel.pk).update(
                clock=timezone.now() - timedelta(seconds=1)
            )
        ).result()
        parked_polls[0].fulfill(response=parked_polls[0].fetch())
        self.expect(second.locator(".eyebrow")).to_have_text("Round 2 / 2")
        # Park the next poll, move round 2 into its reveal, and deliver: the
        # lock retires with round 1, so the trigger re-enables.
        park_armed["on"] = True
        deadline = time.time() + 5
        while len(parked_polls) < 2 and time.time() < deadline:
            second.wait_for_timeout(50)
        self.assertGreaterEqual(len(parked_polls), 2, "no second poll was captured")
        writer.submit(
            lambda: (
                Round.objects.filter(duel=duel, number=2).update(outcome="no_point"),
                Duel.objects.filter(pk=duel.pk).update(
                    state="reveal", clock=timezone.now() + timedelta(seconds=30)
                ),
            )
        ).result()
        parked_polls[1].fulfill(response=parked_polls[1].fetch())
        self.expect(second.locator(".ghost-feedback")).to_be_enabled()
        # Round 2 pauses with its own fresh budget while the old reply is
        # still in flight.
        second.locator(".ghost-feedback").click()
        self.expect(second.locator(".feedback-panel")).to_be_visible()
        second.locator("[data-feedback-cancel]").click()
        self.expect(second.locator(".feedback-panel")).to_have_count(0)
        deadline = time.time() + 5
        while len(held_resumes) < 2 and time.time() < deadline:
            second.wait_for_timeout(50)
        self.assertEqual(len(held_resumes), 2, "the round-2 resume was never captured")
        self.expect(second.locator(".ghost-feedback")).to_be_disabled()
        # Deliver the old round-1 reply: it must not clear round 2's lock.
        held_resumes[0][0].fulfill(response=held_resumes[0][1])
        self.expect(second.locator(".ghost-feedback")).to_be_disabled()
        self.assertEqual(second.locator(".feedback-panel").count(), 0)
        # Deliver round 2's own reply: its lock clears.
        held_resumes[1][0].fulfill(response=held_resumes[1][1])
        self.expect(second.locator(".ghost-feedback")).to_be_enabled()
        self.assertEqual(second.locator(".feedback-panel").count(), 0)

    def test_duel_pending_poll_cannot_discard_confirmed_pause(self):
        duel = Duel.objects.create(
            a=self.admin,
            b=self.student,
            scope=[self.collection.pk],
            size=1,
            mode="invite",
            state="ready",
        )
        Round.objects.create(duel=duel, number=1, target=ensure_default_target(self.item), content=self.content)
        self.open_browser()
        first = self.page(self.live_server_url, 1280)
        self.login(first, self.admin)
        self.switch(first, "en")
        second = self.page(self.live_server_url, 1280)
        self.login(second, self.student)
        self.switch(second, "en")
        for page in (first, second):
            page.evaluate("id => location.hash = 'room/' + id", duel.pk)
            page.locator("#ready").click()
        with patch(
            "arena.ai.judge_audio",
            return_value=(["complete"], {"voice_model": "test", "kind": "knowledge", "judge_mode": "semantic_cloze"}),
        ):
            self.expect(first.locator("#speak")).to_be_visible()
            first.locator("#speak").click()
            self.expect(first.locator("#finish")).to_be_visible()
            first.wait_for_timeout(400)
            first.locator("#finish").click()
            self.expect(first.locator(".timer-bar")).to_be_visible()
        self.expect(second.locator(".timer-bar")).to_be_visible()
        # Hold Bea's successful pause reply AND the next poll: the poll starts
        # (and reads the committed pause) while the pause reply is outstanding.
        parked_pause = []
        pause_armed = {"on": True}

        def park_pause(route):
            if (
                not pause_armed["on"]
                or "feedback_pause" not in (route.request.post_data or "")
            ):
                route.continue_()
                return
            pause_armed["on"] = False
            parked_pause.append((route, route.fetch()))

        second.route("**/api/arena/*/act", park_pause)
        self.addCleanup(lambda: second.unroute("**/api/arena/*/act"))
        parked_poll = []
        poll_armed = {"on": False}

        def park_poll(route):
            if not poll_armed["on"]:
                route.continue_()
                return
            poll_armed["on"] = False
            parked_poll.append((route, route.fetch()))

        second.route("**/api/arena/*", park_poll)
        self.addCleanup(lambda: second.unroute("**/api/arena/*"))
        second.locator(".ghost-feedback").click()
        deadline = time.time() + 5
        while not parked_pause and time.time() < deadline:
            second.wait_for_timeout(50)
        self.assertTrue(parked_pause, "the pause reply was never captured")
        poll_armed["on"] = True
        deadline = time.time() + 5
        while not parked_poll and time.time() < deadline:
            second.wait_for_timeout(50)
        self.assertTrue(parked_poll, "the poll was never captured")
        # Deliver the pause reply first: the accepted click must be kept even
        # though the displayed snapshot cannot confirm the pause yet.
        parked_pause[0][0].fulfill(response=parked_pause[0][1])
        # The outstanding poll then applies the confirmed pause and opens the
        # drawer without a second click.
        parked_poll[0][0].fulfill(response=parked_poll[0][1])
        self.expect(second.locator(".feedback-panel")).to_be_visible()
        self.expect(second.locator("#timer-note")).to_have_text(
            "You are submitting feedback"
        )
        self.expect(second.locator("[data-feedback-cancel]")).to_be_visible()

    def test_duel_superseded_report_reply_keeps_reopened_drawer(self):
        duel = Duel.objects.create(
            a=self.admin,
            b=self.student,
            scope=[self.collection.pk],
            size=2,
            mode="invite",
            state="ready",
        )
        Round.objects.create(duel=duel, number=1, target=ensure_default_target(self.item), content=self.content)
        item2 = Item.objects.create(
            collection=self.collection,
            kind="knowledge",
            title="Second",
            text="Ready two",
        )
        Round.objects.create(duel=duel, number=2, target=ensure_default_target(item2), content=self.content)
        self.open_browser()
        first = self.page(self.live_server_url, 1280)
        self.login(first, self.admin)
        self.switch(first, "en")
        second = self.page(self.live_server_url, 1280)
        self.login(second, self.student)
        self.switch(second, "en")
        for page in (first, second):
            page.evaluate("id => location.hash = 'room/' + id", duel.pk)
            page.locator("#ready").click()
        with patch(
            "arena.ai.judge_audio",
            return_value=(["complete"], {"voice_model": "test", "kind": "knowledge", "judge_mode": "semantic_cloze"}),
        ):
            self.expect(first.locator("#speak")).to_be_visible()
            first.locator("#speak").click()
            self.expect(first.locator("#finish")).to_be_visible()
            first.wait_for_timeout(400)
            first.locator("#finish").click()
            self.expect(first.locator(".timer-bar")).to_be_visible()
        self.expect(second.locator(".timer-bar")).to_be_visible()
        # The opponent pauses so Bea's report commit cannot advance the round.
        first.locator(".ghost-feedback").click()
        self.expect(first.locator(".feedback-panel")).to_be_visible()
        # Bea reports one chip; the successful reply is parked after commit.
        parked_report = []
        report_armed = {"on": True}

        def park_report(route):
            if not report_armed["on"]:
                route.continue_()
                return
            report_armed["on"] = False
            parked_report.append((route, route.fetch()))

        second.route("**/api/feedback", park_report)
        self.addCleanup(lambda: second.unroute("**/api/feedback"))
        second.locator(".ghost-feedback").click()
        self.expect(second.locator(".feedback-panel")).to_be_visible()
        self.press_chip(second, "trivial_point")
        second.locator("[data-feedback-submit]").click()
        deadline = time.time() + 5
        while not parked_report and time.time() < deadline:
            second.wait_for_timeout(50)
        self.assertTrue(parked_report, "the report reply was never captured")
        # Cancel and reopen feedback on the SAME reveal, then check another
        # question chip.
        second.locator("[data-feedback-cancel]").click()
        self.expect(second.locator(".feedback-panel")).to_have_count(0)
        second.locator(".ghost-feedback").click()
        self.expect(second.locator(".feedback-panel")).to_be_visible()
        self.press_chip(second, "too_many_blanks")
        # The older reply is superseded by the reopening: it must not close
        # the replacement drawer or discard its fresh chip.
        parked_report[0][0].fulfill(response=parked_report[0][1])
        self.expect(second.locator(".feedback-panel")).to_be_visible()
        self.expect(
            second.locator('.feedback-panel .chip[data-code="too_many_blanks"]')
        ).to_have_attribute("aria-pressed", "true")
        self.expect(second.locator("#timer-note")).to_contain_text(
            "submitting feedback"
        )

    def test_duel_reverse_report_acks_keep_full_count(self):
        duel = Duel.objects.create(
            a=self.admin,
            b=self.student,
            scope=[self.collection.pk],
            size=2,
            mode="invite",
            state="ready",
        )
        Round.objects.create(duel=duel, number=1, target=ensure_default_target(self.item), content=self.content)
        item2 = Item.objects.create(
            collection=self.collection,
            kind="knowledge",
            title="Second",
            text="Ready two",
        )
        Round.objects.create(duel=duel, number=2, target=ensure_default_target(item2), content=self.content)
        self.open_browser()
        first = self.page(self.live_server_url, 1280)
        self.login(first, self.admin)
        self.switch(first, "en")
        second = self.page(self.live_server_url, 1280)
        self.login(second, self.student)
        self.switch(second, "en")
        for page in (first, second):
            page.evaluate("id => location.hash = 'room/' + id", duel.pk)
            page.locator("#ready").click()
        with patch(
            "arena.ai.judge_audio",
            return_value=(["complete"], {"voice_model": "test", "kind": "knowledge", "judge_mode": "semantic_cloze"}),
        ):
            self.expect(first.locator("#speak")).to_be_visible()
            first.locator("#speak").click()
            self.expect(first.locator("#finish")).to_be_visible()
            first.wait_for_timeout(400)
            first.locator("#finish").click()
            self.expect(first.locator(".timer-bar")).to_be_visible()
        self.expect(second.locator(".timer-bar")).to_be_visible()
        # The opponent pauses so neither report commit can advance the round.
        first.locator(".ghost-feedback").click()
        self.expect(first.locator(".feedback-panel")).to_be_visible()
        parked_report = []
        report_armed = {"on": True}

        def park_report(route):
            if not report_armed["on"]:
                route.continue_()
                return
            report_armed["on"] = False
            parked_report.append((route, route.fetch()))

        second.route("**/api/feedback", park_report)
        self.addCleanup(lambda: second.unroute("**/api/feedback"))
        parked_room = []
        room_armed = {"on": False}
        room_hold = {"on": False}

        def park_room(route):
            if room_hold["on"]:
                parked_room.append((route, route.fetch()))
                return
            if not room_armed["on"]:
                route.continue_()
                return
            room_armed["on"] = False
            parked_room.append((route, route.fetch()))

        second.route("**/api/arena/*", park_room)
        self.addCleanup(lambda: second.unroute("**/api/arena/*"))
        # Report one chip; the successful reply is parked after the commit.
        second.locator(".ghost-feedback").click()
        self.expect(second.locator(".feedback-panel")).to_be_visible()
        self.press_chip(second, "trivial_point")
        second.locator("[data-feedback-submit]").click()
        deadline = time.time() + 5
        while not parked_report and time.time() < deadline:
            second.wait_for_timeout(50)
        self.assertTrue(parked_report, "the first report reply was never captured")
        self.assertEqual(
            parked_report[0][1].status, 200, "the first report commit failed"
        )
        # Cancel, reopen on the same reveal, and only then hold one poll: the
        # reopen's pause act starts later than any poll parked before it, so
        # parking earlier would let the act discard this reply before the
        # merge can be exercised.
        second.locator("[data-feedback-cancel]").click()
        self.expect(second.locator(".feedback-panel")).to_have_count(0)
        report_armed["on"] = True
        second.locator(".ghost-feedback").click()
        self.expect(second.locator(".feedback-panel")).to_be_visible()
        room_armed["on"] = True
        deadline = time.time() + 5
        while not parked_room and time.time() < deadline:
            second.wait_for_timeout(50)
        self.assertTrue(parked_room, "the between-commits poll was never captured")
        self.assertEqual(parked_room[0][1].status, 200, "the poll read failed")
        self.press_chip(second, "too_many_blanks")
        second.locator("[data-feedback-submit]").click()
        deadline = time.time() + 5
        while len(parked_report) < 2 and time.time() < deadline:
            second.wait_for_timeout(50)
        self.assertEqual(len(parked_report), 2, "the second report reply was never captured")
        self.assertEqual(
            parked_report[1][1].status, 200, "the second report commit failed"
        )
        # Deliver the second report first: the drawer closes and both reasons
        # show on the trigger.
        parked_report[1][0].fulfill(response=parked_report[1][1])
        self.expect(second.locator(".ghost-feedback")).to_have_text("⚑ Reported (2)")
        # Deliver the older report, then the between-commits poll. From the
        # same moment every further snapshot is held, so a fresh read cannot
        # mask the regression before the assertion.
        parked_report[0][0].fulfill(response=parked_report[0][1])
        room_hold["on"] = True
        parked_room[0][0].fulfill(response=parked_room[0][1])
        deadline = time.time() + 5
        while len(parked_room) < 2 and time.time() < deadline:
            second.wait_for_timeout(50)
        self.assertEqual(len(parked_room), 2, "the recovery poll was never captured")
        self.expect(second.locator(".ghost-feedback")).to_have_text("⚑ Reported (2)")

    def test_duel_older_unpaused_read_keeps_accepted_pause(self):
        # A settled reveal fixture: no ready-up or recording on the path, so
        # the ordering under test cannot be preempted by setup timing.
        duel = Duel.objects.create(
            a=self.admin,
            b=self.student,
            scope=[self.collection.pk],
            size=1,
            mode="invite",
            state="reveal",
            ready_a=True,
            ready_b=True,
            number=1,
            clock=timezone.now() + timedelta(seconds=30),
        )
        Round.objects.create(
            duel=duel, number=1, target=ensure_default_target(self.item), content=self.content,
            outcome="no_point",
        )
        self.open_browser()
        second = self.page(self.live_server_url, 1280)
        self.login(second, self.student)
        self.switch(second, "en")
        second.evaluate("id => location.hash = 'room/' + id", duel.pk)
        self.expect(second.locator(".ghost-feedback")).to_be_visible()
        # Hold the pause request unforwarded so the next poll starts later
        # but reads the old reveal before the pause commits.
        held_pause = []
        pause_held = {"on": True}

        def hold_pause(route):
            if (
                not pause_held["on"]
                or "feedback_pause" not in (route.request.post_data or "")
            ):
                route.continue_()
                return
            pause_held["on"] = False
            held_pause.append(route)

        second.route("**/api/arena/*/act", hold_pause)
        self.addCleanup(lambda: second.unroute("**/api/arena/*/act"))
        parked_poll = []
        poll_armed = {"on": False}
        room_hold = {"on": False}
        held_polls = []

        def park_room(route):
            if room_hold["on"]:
                held_polls.append((route, route.fetch()))
                return
            if not poll_armed["on"]:
                route.continue_()
                return
            poll_armed["on"] = False
            parked_poll.append((route, route.fetch()))

        second.route("**/api/arena/*", park_room)
        self.addCleanup(lambda: second.unroute("**/api/arena/*"))
        second.locator(".ghost-feedback").click()
        deadline = time.time() + 5
        while not held_pause and time.time() < deadline:
            second.wait_for_timeout(50)
        self.assertTrue(held_pause, "the pause request was never captured")
        poll_armed["on"] = True
        deadline = time.time() + 5
        while not parked_poll and time.time() < deadline:
            second.wait_for_timeout(50)
        self.assertTrue(parked_poll, "the pre-commit poll was never captured")
        # From here every read is held, so the drawer can only open from an
        # explicitly delivered confirming snapshot.
        room_hold["on"] = True
        # Forward the pause and deliver its reply first, then the older
        # unpaused read: the accepted click must survive that snapshot.
        held_pause[0].fulfill(response=held_pause[0].fetch())
        parked_poll[0][0].fulfill(response=parked_poll[0][1])
        # The next confirming snapshot opens the drawer with Cancel.
        deadline = time.time() + 5
        while not held_polls and time.time() < deadline:
            second.wait_for_timeout(50)
        self.assertTrue(held_polls, "the confirming poll was never captured")
        held_polls[0][0].fulfill(response=held_polls[0][1])
        self.expect(second.locator(".feedback-panel")).to_be_visible()
        self.expect(second.locator("#timer-note")).to_have_text(
            "You are submitting feedback"
        )
        self.expect(second.locator("[data-feedback-cancel]")).to_be_visible()
        # Ending the pause via Cancel closes the drawer cleanly.
        second.locator("[data-feedback-cancel]").click()
        self.expect(second.locator(".feedback-panel")).to_have_count(0)

    def test_duel_finished_reopen_unlocks_submit_and_updates_badge(self):
        duel = Duel.objects.create(
            a=self.admin,
            b=self.student,
            scope=[self.collection.pk],
            size=1,
            mode="invite",
            state="ready",
        )
        Round.objects.create(duel=duel, number=1, target=ensure_default_target(self.item), content=self.content)
        self.open_browser()
        first = self.page(self.live_server_url, 1280)
        self.login(first, self.admin)
        self.switch(first, "en")
        second = self.page(self.live_server_url, 1280)
        self.login(second, self.student)
        self.switch(second, "en")
        for page in (first, second):
            page.evaluate("id => location.hash = 'room/' + id", duel.pk)
            page.locator("#ready").click()
        with patch(
            "arena.ai.judge_audio",
            return_value=(["complete"], {"voice_model": "test", "kind": "knowledge", "judge_mode": "semantic_cloze"}),
        ):
            self.expect(first.locator("#speak")).to_be_visible()
            first.locator("#speak").click()
            self.expect(first.locator("#finish")).to_be_visible()
            first.wait_for_timeout(400)
            first.locator("#finish").click()
            self.expect(first.locator(".timer-bar")).to_be_visible()
        # No reveal report: the short reveal expires into the finished review.
        self.expect(second.locator(".round-item")).to_have_count(1, timeout=30000)
        # From here a finished acknowledgement must never re-read the room.
        room_gets = []
        second.on(
            "request",
            lambda r: room_gets.append(r.url)
            if r.method == "GET" and r.url.endswith(f"/api/arena/{duel.pk}")
            else None,
        )
        # Park the first finished report's reply after the commit.
        parked_report = []
        report_armed = {"on": True}

        def park_report(route):
            if not report_armed["on"]:
                route.continue_()
                return
            report_armed["on"] = False
            parked_report.append((route, route.fetch()))

        second.route("**/api/feedback", park_report)
        self.addCleanup(lambda: second.unroute("**/api/feedback"))
        round_item = second.locator(".round-item").nth(0)
        round_item.locator("summary").click()
        round_item.locator(".ghost-feedback").click()
        panel = second.locator(".feedback-panel")
        self.expect(panel).to_be_visible()
        self.press_chip(second, "trivial_point")
        second.locator("[data-feedback-submit]").click()
        deadline = time.time() + 5
        while not parked_report and time.time() < deadline:
            second.wait_for_timeout(50)
        self.assertTrue(parked_report, "the report reply was never captured")
        # Cancel and reopen the same finished round: the new opening must
        # start unlocked with a fresh selection.
        second.locator("[data-feedback-cancel]").click()
        self.expect(panel).to_have_count(0)
        round_item.locator(".ghost-feedback").click()
        self.expect(panel).to_be_visible()
        submit = second.locator("[data-feedback-submit]")
        self.press_chip(second, "too_many_blanks")
        # The new opening starts unlocked: Submit is enabled once a chip is
        # selected (the inherited lock would keep it disabled even then).
        self.expect(submit).to_be_enabled()
        # The older reply is superseded: it records its reason and refreshes
        # the badge and Sent chips without touching the replacement drawer.
        parked_report[0][0].fulfill(response=parked_report[0][1])
        self.expect(round_item.locator(".tag.reported")).to_have_text("⚑ 1")
        self.expect(panel).to_be_visible()
        self.expect(
            second.locator('.feedback-panel .chip[data-code="too_many_blanks"]')
        ).to_have_attribute("aria-pressed", "true")
        self.expect(submit).to_be_enabled()
        # The fresh selection still saves, with zero additional room reads.
        with second.expect_response(
            lambda r: r.request.method == "POST" and r.url.endswith("/api/feedback")
        ):
            submit.click()
        self.expect(panel).to_have_count(0)
        self.expect(round_item.locator(".tag.reported")).to_have_text("⚑ 2")
        self.assertEqual(room_gets, [])

    def test_duel_opening_awaits_own_pause_and_resume_blocks_reopen(self):
        # A settled reveal fixture keeps the focus on reply ordering. The
        # player returns to a reveal their previous session left paused.
        duel = Duel.objects.create(
            a=self.admin,
            b=self.student,
            scope=[self.collection.pk],
            size=1,
            mode="invite",
            state="reveal",
            ready_a=True,
            ready_b=True,
            number=1,
            clock=timezone.now() + timedelta(seconds=30),
            pause_b_since=timezone.now(),
        )
        Round.objects.create(
            duel=duel,
            number=1,
            target=ensure_default_target(self.item),
            content=self.content,
            outcome="no_point",
        )
        self.open_browser()
        second = self.page(self.live_server_url, 1280)
        self.login(second, self.student)
        self.switch(second, "en")
        second.evaluate("id => location.hash = 'room/' + id", duel.pk)
        self.expect(second.locator(".ghost-feedback")).to_be_visible()
        posted = []

        def record_report(route):
            posted.append(route.request.post_data)
            route.continue_()

        second.route("**/api/feedback", record_report)
        self.addCleanup(lambda: second.unroute("**/api/feedback"))
        held_pause = []
        held_resume = []
        pause_posts = []
        pause_held = {"on": True}
        resume_held = {"on": False}

        def hold_act(route):
            body = route.request.post_data or ""
            if "feedback_pause" in body:
                pause_posts.append(body)
                if pause_held["on"]:
                    pause_held["on"] = False
                    held_pause.append(route)
                    return
            elif "feedback_resume" in body and resume_held["on"]:
                resume_held["on"] = False
                held_resume.append(route)
                return
            route.continue_()

        second.route("**/api/arena/*/act", hold_act)
        self.addCleanup(lambda: second.unroute("**/api/arena/*/act"))
        # The click's pause POST is held before it reaches Django.
        second.locator(".ghost-feedback").click()
        self.expect(second.locator(".ghost-feedback")).to_be_disabled()
        deadline = time.time() + 5
        while not held_pause and time.time() < deadline:
            second.wait_for_timeout(50)
        self.assertTrue(held_pause, "the reopen pause was never captured")
        # A real poll still reads the previous pause: a bare me_paused
        # snapshot must not open the drawer (exposing Cancel) before the
        # click's own pause has been accepted.
        parked_polls = []
        park_armed = {"on": True}

        def park_room(route):
            if not park_armed["on"]:
                route.continue_()
                return
            park_armed["on"] = False
            parked_polls.append((route, route.fetch()))

        second.route("**/api/arena/*", park_room)
        self.addCleanup(lambda: second.unroute("**/api/arena/*"))
        deadline = time.time() + 5
        while not parked_polls and time.time() < deadline:
            second.wait_for_timeout(50)
        self.assertTrue(parked_polls, "the previous-pause poll was never captured")
        payload = json.loads(parked_polls[0][1].text())
        self.assertTrue(payload["pause"]["me_paused"])
        parked_polls[0][0].fulfill(response=parked_polls[0][1])
        second.wait_for_timeout(800)
        self.assertEqual(
            second.locator(".feedback-panel").count(),
            0,
            "an unaccepted click opened the drawer from an older pause",
        )
        # Forward the held pause: its own acceptance now lets the already
        # displayed paused reveal open the drawer.
        held_pause[0].fulfill(response=held_pause[0].fetch())
        self.expect(second.locator(".feedback-panel")).to_be_visible()
        # Hold Cancel's resume across real redraws: the trigger stays
        # unavailable, so the resume write cannot be overtaken by a new
        # opening.
        resume_held["on"] = True
        second.locator("[data-feedback-cancel]").click()
        self.expect(second.locator(".feedback-panel")).to_have_count(0)
        self.expect(second.locator(".ghost-feedback")).to_be_disabled()
        second.wait_for_timeout(800)
        self.expect(second.locator(".ghost-feedback")).to_be_disabled()
        self.assertEqual(len(pause_posts), 1, "a reopen POST started during a resume")
        # Settle the resume: the server unpauses and the trigger re-enables.
        held_resume[0].fulfill(response=held_resume[0].fetch())
        self.expect(second.locator(".ghost-feedback")).to_be_enabled()
        # A legitimate open saves its own payload.
        second.locator(".ghost-feedback").click()
        self.expect(second.locator(".feedback-panel")).to_be_visible()
        self.press_chip(second, "too_many_blanks")
        second.locator("[data-feedback-submit]").click()
        self.expect(second.locator(".feedback-panel")).to_have_count(0)
        self.expect(second.locator(".ghost-feedback")).to_have_text("⚑ Reported (1)")
        self.assertIn("too_many_blanks", posted[-1])
        # Reopen once and cancel: the next real poll must find the server
        # unpaused and the drawer must stay closed.
        second.locator(".ghost-feedback").click()
        self.expect(second.locator(".feedback-panel")).to_be_visible()
        second.locator("[data-feedback-cancel]").click()
        self.expect(second.locator(".feedback-panel")).to_have_count(0)
        park_armed["on"] = True
        parked_count = len(parked_polls)
        deadline = time.time() + 5
        while len(parked_polls) <= parked_count and time.time() < deadline:
            second.wait_for_timeout(50)
        self.assertTrue(
            len(parked_polls) > parked_count, "the post-cancel poll was never captured"
        )
        payload = json.loads(parked_polls[-1][1].text())
        self.assertFalse(payload["pause"]["me_paused"], "the server reinstated the pause")
        parked_polls[-1][0].fulfill(response=parked_polls[-1][1])
        self.expect(second.locator(".feedback-panel")).to_have_count(0)
        second.wait_for_timeout(1000)
        self.expect(second.locator(".feedback-panel")).to_have_count(0)
        self.assertEqual(len(pause_posts), 3, "an unexpected extra pause POST was sent")

    def test_duel_finished_failure_keeps_retry_enabled_after_redraw(self):
        duel = Duel.objects.create(
            a=self.admin,
            b=self.student,
            scope=[self.collection.pk],
            size=1,
            mode="invite",
            state="finished",
            ready_a=True,
            ready_b=True,
        )
        Round.objects.create(
            duel=duel,
            number=1,
            target=ensure_default_target(self.item),
            content=self.content,
            outcome="no_point",
        )
        self.open_browser()
        second = self.page(self.live_server_url, 1280)
        self.login(second, self.student)
        self.switch(second, "en")
        second.evaluate("id => location.hash = 'room/' + id", duel.pk)
        self.expect(second.locator(".round-item")).to_have_count(1)
        # From here every acknowledgement and failure must settle without
        # re-reading the room.
        room_gets = []
        second.on(
            "request",
            lambda r: room_gets.append(r.url)
            if r.method == "GET" and r.url.endswith(f"/api/arena/{duel.pk}")
            else None,
        )
        # The first report's reply parks after its commit; the second parks
        # unforwarded so it can fail while the first reply is delivered.
        parked = []
        report_seq = {"n": 0}

        def handle_report(route):
            report_seq["n"] += 1
            if report_seq["n"] == 1:
                parked.append(("first", route, route.fetch()))
                return
            if report_seq["n"] == 2:
                parked.append(("second", route, None))
                return
            route.continue_()

        second.route("**/api/feedback", handle_report)
        self.addCleanup(lambda: second.unroute("**/api/feedback"))
        round_item = second.locator(".round-item").nth(0)
        round_item.locator("summary").click()
        round_item.locator(".ghost-feedback").click()
        panel = second.locator(".feedback-panel")
        self.expect(panel).to_be_visible()
        self.press_chip(second, "trivial_point")
        second.locator("[data-feedback-submit]").click()
        deadline = time.time() + 5
        while len(parked) < 1 and time.time() < deadline:
            second.wait_for_timeout(50)
        self.assertEqual(parked[0][0], "first", "the first report reply was never captured")
        # Cancel, reopen, and start a second submission with another chip.
        second.locator("[data-feedback-cancel]").click()
        self.expect(panel).to_have_count(0)
        round_item.locator(".ghost-feedback").click()
        self.expect(panel).to_be_visible()
        self.press_chip(second, "too_many_blanks")
        second.locator("[data-feedback-submit]").click()
        deadline = time.time() + 5
        while len(parked) < 2 and time.time() < deadline:
            second.wait_for_timeout(50)
        self.assertEqual(parked[1][0], "second", "the second report was never captured")
        # Deliver the first success while the second is pending: badge and
        # Sent chip update, but the second drawer stays locked.
        parked[0][1].fulfill(response=parked[0][2])
        self.expect(round_item.locator(".tag.reported")).to_have_text("⚑ 1")
        self.expect(panel).to_be_visible()
        self.expect(second.locator("[data-feedback-submit]")).to_be_disabled()
        self.expect(
            second.locator('.feedback-panel .chip[data-code="trivial_point"]')
        ).to_have_attribute("aria-pressed", "false")
        # The second submission fails: the redrawn panel must re-derive the
        # lock so Submit retries with the same checked chip, with no room GET.
        parked[1][1].fulfill(
            status=503,
            content_type="application/json",
            body='{"error": "Injected outage"}',
        )
        self.expect(second.locator("#notice")).to_contain_text("Injected outage")
        self.expect(second.locator("[data-feedback-submit]")).to_be_enabled()
        self.expect(
            second.locator('.feedback-panel .chip[data-code="too_many_blanks"]')
        ).to_have_attribute("aria-pressed", "true")
        second.locator("[data-feedback-submit]").click()
        self.expect(panel).to_have_count(0)
        self.expect(round_item.locator(".tag.reported")).to_have_text("⚑ 2")
        self.assertEqual(room_gets, [])

    def test_duel_sent_reason_pruned_from_selection_counts_zero(self):
        duel = Duel.objects.create(
            a=self.admin,
            b=self.student,
            scope=[self.collection.pk],
            size=1,
            mode="invite",
            state="finished",
            ready_a=True,
            ready_b=True,
        )
        Round.objects.create(
            duel=duel,
            number=1,
            target=ensure_default_target(self.item),
            content=self.content,
            outcome="no_point",
        )
        self.open_browser()
        second = self.page(self.live_server_url, 1280)
        self.login(second, self.student)
        self.switch(second, "en")
        second.evaluate("id => location.hash = 'room/' + id", duel.pk)
        self.expect(second.locator(".round-item")).to_have_count(1)
        room_gets = []
        second.on(
            "request",
            lambda r: room_gets.append(r.url)
            if r.method == "GET" and r.url.endswith(f"/api/arena/{duel.pk}")
            else None,
        )
        report_posts = []
        second.on(
            "request",
            lambda r: report_posts.append(r.url)
            if r.method == "POST" and r.url.endswith("/api/feedback")
            else None,
        )
        # The first report's reply parks after its commit.
        parked_report = []
        report_armed = {"on": True}

        def park_report(route):
            if not report_armed["on"]:
                route.continue_()
                return
            report_armed["on"] = False
            parked_report.append((route, route.fetch()))

        second.route("**/api/feedback", park_report)
        self.addCleanup(lambda: second.unroute("**/api/feedback"))
        round_item = second.locator(".round-item").nth(0)
        round_item.locator("summary").click()
        round_item.locator(".ghost-feedback").click()
        panel = second.locator(".feedback-panel")
        self.expect(panel).to_be_visible()
        self.press_chip(second, "trivial_point")
        second.locator("[data-feedback-submit]").click()
        deadline = time.time() + 5
        while not parked_report and time.time() < deadline:
            second.wait_for_timeout(50)
        self.assertTrue(parked_report, "the report reply was never captured")
        # Cancel, reopen, and check the SAME chip before the reply arrives.
        second.locator("[data-feedback-cancel]").click()
        self.expect(panel).to_have_count(0)
        round_item.locator(".ghost-feedback").click()
        self.expect(panel).to_be_visible()
        self.press_chip(second, "trivial_point")
        # Deliver the older success: the chip just became Sent, so the live
        # selection is pruned to zero — Submit must not offer a duplicate POST.
        parked_report[0][0].fulfill(response=parked_report[0][1])
        self.expect(round_item.locator(".tag.reported")).to_have_text("⚑ 1")
        self.expect(panel).to_be_visible()
        submit = second.locator("[data-feedback-submit]")
        self.expect(submit).to_have_text("Submit feedback (0)")
        self.expect(submit).to_be_disabled()
        self.expect(
            second.locator('.feedback-panel .chip[data-code="trivial_point"]')
        ).to_have_attribute("aria-pressed", "false")
        # No duplicate POST and no room read follow the acknowledgement.
        second.wait_for_timeout(1200)
        self.assertEqual(len(report_posts), 1)
        self.assertEqual(room_gets, [])

    def test_classical_open_qa_study_item_route_and_format_feedback_mobile(self):
        classical = Item.objects.create(
            collection=self.collection,
            kind="classical",
            title="示儿",
            text="死去元知万事空，但悲不见九州同。",
            payload={"genre": "poem", "source_id": "shier_ui"},
        )
        open_qa_card = {
            "format": "open_qa",
            "prompt": "《示儿》表达了诗人怎样的情感？",
            "reference": "表达了诗人渴望国家统一的爱国情感。",
            "key_points": ["渴望统一", "爱国情感"],
            "explanation": "临终嘱托。",
        }
        cloze_card = {
            "format": "cloze",
            "prompt": "“死去元知万事空”的“元”意为___。",
            "answers": ["本来"],
            "explanation": "通“原”，本来。",
        }
        t_theme = Target.objects.create(
            item=classical,
            key="theme:0",
            dimension="theme",
            question_format="open_qa",
            order=0,
        )
        Card.objects.create(target=t_theme, content=open_qa_card)
        t_gloss = Target.objects.create(
            item=classical,
            key="gloss:u1:0",
            dimension="gloss",
            question_format="cloze",
            order=1,
        )
        Card.objects.create(target=t_gloss, content=cloze_card)

        self.open_browser()
        page = self.page(self.live_server_url, 390)
        self.login(page, self.student)
        page.evaluate("location.hash = 'library'")
        entry = page.locator(f".entry[data-id='{classical.pk}']")
        self.expect(entry).to_contain_text("古诗词")
        self.expect(entry).to_contain_text("2/2 可用")
        entry.locator("a", has_text="专项学习此篇").click()
        self.expect(page).to_have_url(re.compile(rf"#study/item/{classical.pk}$"))
        self.expect(page.locator("details.scope-items")).to_have_attribute("open", "")
        checked_items = page.locator('input[name="items"]:checked')
        self.expect(checked_items).to_have_count(1)
        self.expect(checked_items.first).to_have_value(str(classical.pk))
        self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), 390)

        page.locator("#setup button.accent").click()
        self.expect(page.locator(".meta")).to_have_text("第 1 张，共 2 张")

        saw_open_qa = False
        saw_cloze = False
        for idx in range(2):
            if idx == 1:
                page.locator("#next").click()
            self.expect(page.locator(".meta")).to_have_text(f"第 {idx + 1} 张，共 2 张")
            self.expect(page.locator(".study-card .eyebrow")).to_contain_text("示儿")
            is_open_qa = page.locator(".study-card .blank").count() == 0
            page.locator(".ghost-feedback").click()
            panel = page.locator(".feedback-panel")
            self.expect(panel).to_be_visible()
            if is_open_qa:
                saw_open_qa = True
                self.expect(panel.locator('[data-code="unclear_question"]')).to_have_count(1)
                self.expect(panel.locator('[data-code="answer_too_long"]')).to_have_count(1)
                self.expect(panel.locator('[data-code="trivial_point"]')).to_have_count(1)
                self.expect(panel.locator('[data-code="too_many_blanks"]')).to_have_count(0)
                self.expect(panel.locator('[data-code="blank_too_long"]')).to_have_count(0)
                page.locator("[data-feedback-cancel]").click()
                page.locator("#forgot").click()
                self.expect(page.locator(".open-qa-back")).to_be_visible()
                self.expect(page.locator(".open-qa-back")).to_contain_text("参考答案")
                self.expect(page.locator(".open-qa-back")).to_contain_text("渴望统一")
                self.switch(page, "en")
                self.expect(page.locator(".open-qa-back")).to_contain_text("Reference answer")
                self.expect(page.locator(".open-qa-back")).to_contain_text("Key points")
                page.locator(".ghost-feedback").click()
                self.expect(
                    page.locator('.feedback-panel [data-code="unclear_question"]')
                ).to_have_text("Question wording is unclear")
                page.locator("[data-feedback-cancel]").click()
                self.switch(page, "zh-CN")
            else:
                saw_cloze = True
                self.expect(panel.locator('[data-code="too_many_blanks"]')).to_have_count(1)
                self.expect(panel.locator('[data-code="blank_too_long"]')).to_have_count(1)
                self.expect(panel.locator('[data-code="unclear_question"]')).to_have_count(0)
                self.expect(panel.locator('[data-code="answer_too_long"]')).to_have_count(0)
                page.locator("[data-feedback-cancel]").click()
                page.locator("#forgot").click()
                self.expect(page.locator(".answers ol")).to_be_visible()
            self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), 390)

        self.assertTrue(saw_open_qa and saw_cloze)

    def test_invite_item_scoped_open_qa_duel_xss_escape_and_feedback(self):
        classical = Item.objects.create(
            collection=self.collection,
            kind="classical",
            title="<img src=x onerror=window.__xss=1>示儿",
            text="死去元知万事空，但悲不见九州同。",
            payload={"genre": "poem", "source_id": "shier_xss"},
        )
        t_theme = Target.objects.create(
            item=classical,
            key="theme:0",
            dimension="theme",
            question_format="open_qa",
            order=0,
        )
        Card.objects.create(
            target=t_theme,
            content={
                "format": "open_qa",
                "prompt": "《示儿》表达了什么情感？<b>safe</b>",
                "reference": "渴望国家统一。",
                "key_points": ["爱国"],
                "explanation": "临终诗作。",
            },
        )
        self.open_browser()
        first = self.page(self.live_server_url, 1280)
        self.login(first, self.admin)
        second = self.page(self.live_server_url.replace("localhost", "127.0.0.1"), 390)
        self.login(second, self.student)
        self.install_mic_hooks(first)
        self.install_mic_hooks(second)

        first.evaluate("location.hash = 'arena'")
        self.expect(first.locator("details.scope-items")).to_be_hidden()
        first.locator('select[name="mode"]').select_option("invite")
        self.expect(first.locator("details.scope-items")).to_be_visible()
        first.locator("details.scope-items > summary").click()
        self.expect(first.locator(f'input[name="items"][value="{classical.pk}"]')).to_be_visible()
        first.locator(f'input[name="items"][value="{self.item.pk}"]').uncheck()
        first.locator('select[name="player"]').select_option(str(self.student.pk))
        first.locator('input[name="size"]').fill("1")
        first.locator("#join-button").click()
        self.expect(first).to_have_url(re.compile(r"#room/\d+$"))
        self.expect(first.locator("h2")).to_have_text("已发出邀请")
        self.expect(first.locator(".study-card")).to_contain_text("<img src=x onerror=window.__xss=1>示儿")
        self.assertIsNone(first.evaluate("window.__xss ?? null"))

        second.evaluate("location.hash = 'arena'")
        second.locator(".list-row").first.click()
        self.expect(second.locator("#accept")).to_be_visible()
        second.locator("#accept").click()
        self.expect(second.locator("#ready")).to_be_visible()
        self.expect(second.get_by_role("progressbar")).to_have_count(0)
        self.assertLessEqual(second.evaluate("document.documentElement.scrollWidth"), 390)

        first.locator("#ready").click()
        self.expect(first.locator("#ready")).to_have_count(0)
        second.locator("#ready").click()
        self.expect(second.locator("#ready")).to_have_count(0)
        self.expect(first.locator("#speak")).to_be_visible(timeout=10000)
        self.expect(first.locator(".study-card .blank")).to_have_count(0)
        self.expect(first.locator(".question")).to_contain_text("<b>safe</b>")
        self.expect(first.locator(".eyebrow")).to_contain_text("主旨情感")

        with patch(
            "arena.ai.judge_audio",
            return_value=(
                ["complete"],
                {"voice_model": "test", "kind": "classical", "judge_mode": "open_qa"},
            ),
        ):
            first.locator("#speak").click()
            self.expect(first.locator("#finish")).to_be_visible()
            first.wait_for_timeout(300)
            first.locator("#finish").click()
            self.expect(first.locator(".open-qa-back")).to_be_visible()

        first.locator(".ghost-feedback").click()
        panel = first.locator(".feedback-panel")
        self.expect(panel.locator('[data-code="unclear_question"]')).to_have_count(1)
        self.expect(panel.locator('[data-code="too_many_blanks"]')).to_have_count(0)
        self.press_chip(first, "unclear_question")
        first.locator("[data-feedback-submit]").click()
        self.expect(panel).to_have_count(0)
        self.assertIsNone(first.evaluate("window.__xss ?? null"))

        writer = ThreadPoolExecutor(max_workers=1)
        self.addCleanup(writer.shutdown)
        writer.submit(
            lambda: Duel.objects.filter(state="reveal").update(
                clock=timezone.now() - timedelta(seconds=1)
            )
        ).result()
        self.expect(first.locator(".round-item")).to_have_count(1)
        first.locator(".round-item summary").click()
        self.expect(first.locator(".round-item .open-qa-back")).to_be_visible()
        self.expect(first.locator(".round-item .tag.reported")).to_have_text("⚑ 1")

    def test_admin_classical_yaml_upload_passage_attribution_and_targets(self):
        import tempfile

        yaml_text = """type: classical
source_id: test_poem_37
translation:
  schema_version: 1
  source_id: test_poem_37
  category: 古诗词
  title: 乞巧
  source:
    text: |
      七夕今宵看碧霄，
      牵牛织女渡河桥。
  units:
    - id: 1
      original: 七夕今宵看碧霄，牵牛织女渡河桥。
      translation: 七夕之夜，抬头仰望碧蓝的天空，想象牛郎织女渡过鹊桥相会。
      glosses:
        - term: 今宵
          category: 固定词组
          meaning: 今晚。
comprehension:
  schema_version: 1
  source_id: test_poem_37
  category: 古诗词
  title: 乞巧
  theme:
    core: 表达了人们追求幸福与巧艺的美好愿望。
"""
        self.open_browser()
        page = self.page(self.live_server_url, 1280)
        self.login(page, self.admin)
        page.evaluate("location.hash = 'admin'")
        page.locator('#import select[name="format"]').select_option("classical")
        with tempfile.NamedTemporaryFile("w", suffix=".yaml", delete=False, encoding="utf-8") as tmp:
            tmp.write(yaml_text)
            tmp_path = tmp.name
        self.addCleanup(lambda: os.path.exists(tmp_path) and os.unlink(tmp_path))
        page.locator('#import input[type="file"]').set_input_files(tmp_path)
        page.locator("#import button.accent").click()
        self.expect(page.locator("#report")).to_contain_text("新增 1 篇")

        page.locator('#import select[name="format"]').select_option("passage")
        page.locator('#import input[name="title"]').fill("静夜思")
        page.locator('#import input[name="author"]').fill("李白")
        page.locator('#import input[name="period"]').fill("唐")
        page.locator('#import input[name="source"]').fill("李太白全集")
        page.locator('#import textarea[name="text"]').fill("床前明月光，\n疑是地上霜。")
        page.locator("#import button.accent").click()
        self.expect(page.locator("#report")).to_contain_text("已将 1 条加入出题队列")

        writer = ThreadPoolExecutor(max_workers=1)
        self.addCleanup(writer.shutdown)
        passage_item = writer.submit(
            lambda: Item.objects.get(kind="passage", title="静夜思")
        ).result()
        self.assertEqual(
            passage_item.payload.get("attribution"),
            {"author": "李白", "period": "唐", "source": "李太白全集"},
        )
        classical_item = writer.submit(
            lambda: Item.objects.get(kind="classical", source_id="test_poem_37")
        ).result()

        page.set_viewport_size({"width": 390, "height": 844})
        page.evaluate("location.hash = 'manage'")
        entry = page.locator(f".entry[data-id='{classical_item.pk}']")
        self.expect(entry).to_contain_text("古诗词")
        entry.locator("details.targets-panel > summary").click()
        self.expect(entry.locator(".target-row").first).to_be_visible()
        entry.locator(".target-row details > summary").first.click()
        self.expect(entry.locator(".target-row .answers").first).to_be_visible()
        self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), 390)

        before_jobs = writer.submit(lambda: Job.objects.filter(item=classical_item, kind="card").count()).result()
        entry.locator('.target-row [data-target-action="refresh"]').first.click()
        self.expect(entry.locator(".target-row").first).to_contain_text("排队中")
        after_jobs = writer.submit(lambda: Job.objects.filter(item=classical_item, kind="card").count()).result()
        self.assertEqual(after_jobs, before_jobs + 1)

        # Admin feedback snapshot renders open_qa + target metadata + unclear_question filter.
        open_target = writer.submit(
            lambda: Target.objects.filter(item=classical_item, question_format="open_qa").first()
        ).result()
        open_card = writer.submit(
            lambda: Card.objects.filter(target=open_target, active=True).first()
        ).result()
        writer.submit(
            lambda: Feedback.objects.create(
                user=self.student,
                item=classical_item,
                target=open_target,
                scene="study",
                card=open_card,
                categories=["question"],
                reasons=["unclear_question"],
                categories_csv=",question,",
                reasons_csv=",unclear_question,",
                snapshot={
                    "scene": "study",
                    "target": {
                        "id": open_target.pk,
                        "key": open_target.key,
                        "dimension": open_target.dimension,
                        "question_format": "open_qa",
                    },
                    "content": open_card.content,
                },
            )
        ).result()
        page.evaluate("location.hash = 'feedback'")
        page.locator('select[name="reason"]').select_option("unclear_question")
        page.locator(".searchbar button").click()
        fb_card = page.locator(".fb-card")
        self.expect(fb_card).to_have_count(1)
        self.expect(fb_card).to_contain_text("问题表述不清楚")
        self.expect(fb_card).to_contain_text("参考答案")
        self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), 390)

    def test_invite_unchanged_item_list_and_match_body_omit_raw_items(self):
        extra = Item.objects.create(
            collection=self.collection,
            kind="knowledge",
            title="Second item",
            text="Second text for invite scope test.",
        )
        Card.objects.create(target=ensure_default_target(extra), content=self.content)
        self.open_browser()
        page = self.page(self.live_server_url, 1280)
        self.login(page, self.admin)
        captured = []

        def capture_enter(route):
            captured.append(json.loads(route.request.post_data or "{}"))
            route.continue_()

        page.route("**/api/arena/enter", capture_enter)
        self.addCleanup(lambda: page.unroute("**/api/arena/enter"))
        page.evaluate("location.hash = 'arena'")
        page.locator('select[name="mode"]').select_option("invite")
        page.locator("details.scope-items > summary").click()
        self.expect(page.locator(f'input[name="items"][value="{extra.pk}"]')).to_be_checked()
        page.locator('select[name="player"]').select_option(str(self.student.pk))
        page.locator('input[name="size"]').fill("1")
        page.locator("#join-button").click()
        self.expect(page).to_have_url(re.compile(r"#room/\d+$"))
        self.assertEqual(len(captured), 1)
        self.assertNotIn("items", captured[0])
        self.assertEqual(captured[0]["collections"], [self.collection.pk])

        # Switching back to matchmaking after narrowing in invite omits items too.
        page.evaluate("location.hash = 'arena'")
        page.locator('select[name="mode"]').select_option("invite")
        page.locator("details.scope-items > summary").click()
        self.expect(page.locator(f'input[name="items"][value="{extra.pk}"]')).to_be_checked()
        page.locator(f'input[name="items"][value="{extra.pk}"]').uncheck()
        page.locator('select[name="mode"]').select_option("match")
        self.expect(page.locator("details.scope-items")).to_be_hidden()
        page.locator("#join-button").click()
        self.expect(page.locator("#leave")).to_be_visible()
        self.assertEqual(len(captured), 2)
        self.assertNotIn("items", captured[1])

    def test_study_item_preselect_stale_singleton_and_delayed_load(self):
        archived = Item.objects.create(
            collection=self.collection,
            kind="knowledge",
            title="Archived",
            text="Old item",
            archived=True,
        )
        self.open_browser()
        page = self.page(self.live_server_url, 390)
        self.login(page, self.student)

        # (a) Stale / archived #study/item/<id> unchecks collections and refuses to start.
        page.evaluate(f"location.hash = 'study/item/{archived.pk}'")
        self.expect(page.locator("#notice")).to_contain_text("找不到该条目")
        self.expect(page.locator('input[name="collections"]:checked')).to_have_count(0)
        page.locator("#setup button.accent").click()
        self.expect(page).to_have_url(re.compile(rf"#study/item/{archived.pk}$"))

        # (b) Singleton collection keeps items=[self.item.pk] even after a second item is added.
        start_bodies = []

        def capture_start(route):
            start_bodies.append(json.loads(route.request.post_data or "{}"))
            route.continue_()

        page.route("**/api/study/start", capture_start)
        self.addCleanup(lambda: page.unroute("**/api/study/start"))
        page.evaluate(f"location.hash = 'study/item/{self.item.pk}'")
        self.expect(page.locator(f'input[name="items"][value="{self.item.pk}"]')).to_be_checked()
        writer = ThreadPoolExecutor(max_workers=1)
        self.addCleanup(writer.shutdown)

        def add_second():
            extra = Item.objects.create(
                collection=self.collection, kind="knowledge", title="Late item", text="Late text"
            )
            Card.objects.create(target=ensure_default_target(extra), content=self.content)
            return extra.pk

        extra_pk = writer.submit(add_second).result()
        page.locator("#setup button.accent").click()
        self.expect(page).to_have_url(re.compile(r"#practice$"))
        self.assertEqual(start_bodies[-1]["items"], [self.item.pk])
        self.expect(page.locator(".meta")).to_have_text("第 1 张，共 1 张")

        # (c) Same-form race: holding initial item lookup gates Start (no native GET reload),
        # and a delayed per-collection load on that SAME form cannot overwrite the pin.
        held_init = []
        held_col = []

        def hold_scopes(route):
            url = route.request.url
            if "collection=" in url:
                held_col.append((route, route.fetch()))
                return
            held_init.append((route, route.fetch()))

        page.route("**/api/scope/items*", hold_scopes)
        page.evaluate(f"location.hash = 'study/item/{self.item.pk}'")
        deadline = time.time() + 5
        while not held_init and time.time() < deadline:
            page.wait_for_timeout(50)
        self.assertTrue(held_init)
        start_btn = page.locator("#setup button.accent")
        self.expect(start_btn).to_be_disabled()
        page.locator("#setup [name=count]").fill("4")
        page.evaluate("document.querySelector('#setup').requestSubmit()")
        page.wait_for_timeout(200)
        self.expect(page).to_have_url(re.compile(rf"#study/item/{self.item.pk}$"))

        page.locator("details.scope-items > summary").click()
        deadline = time.time() + 5
        while not held_col and time.time() < deadline:
            page.wait_for_timeout(50)
        self.assertTrue(held_col)

        # Release initial item lookup first -> pins self.item.pk and unchecks extra_pk.
        held_init[0][0].fulfill(response=held_init[0][1])
        self.expect(start_btn).to_be_enabled()
        self.expect(page.locator(f'input[name="items"][value="{self.item.pk}"]')).to_be_checked()
        self.expect(page.locator(f'input[name="items"][value="{extra_pk}"]')).not_to_be_checked()

        # Now release the delayed per-collection response -> must be dropped.
        held_col[0][0].fulfill(response=held_col[0][1])
        page.wait_for_timeout(200)
        self.expect(page.locator(f'input[name="items"][value="{extra_pk}"]')).not_to_be_checked()
        start_btn.click()
        self.expect(page).to_have_url(re.compile(r"#practice$"))
        self.assertEqual(start_bodies[-1]["items"], [self.item.pk])

    def test_invite_mode_switch_during_pending_scope_fetch(self):
        extra = Item.objects.create(
            collection=self.collection, kind="knowledge", title="Extra", text="Extra text"
        )
        Card.objects.create(target=ensure_default_target(extra), content=self.content)
        other_col = Collection.objects.create(name="Other")
        other_item = Item.objects.create(
            collection=other_col, kind="knowledge", title="Other item", text="Other text"
        )
        Card.objects.create(target=ensure_default_target(other_item), content=self.content)

        self.open_browser()
        page = self.page(self.live_server_url, 1280)
        self.login(page, self.admin)
        page_errors = []
        page.on("pageerror", lambda err: page_errors.append(str(err)))
        enter_bodies = []

        def capture_enter(route):
            enter_bodies.append(json.loads(route.request.post_data or "{}"))
            route.continue_()

        held_other = []

        def hold_other(route):
            if f"collection={other_col.pk}" in route.request.url:
                held_other.append((route, route.fetch()))
                return
            route.continue_()

        page.route("**/api/arena/enter", capture_enter)
        page.route("**/api/scope/items*", hold_other)
        self.addCleanup(lambda: page.unroute("**/api/arena/enter"))
        self.addCleanup(lambda: page.unroute("**/api/scope/items*"))

        page.evaluate("location.hash = 'arena'")
        page.locator('select[name="mode"]').select_option("invite")
        page.locator(f'details.scope-items[data-collection="{self.collection.pk}"] > summary').click()
        self.expect(page.locator(f'input[name="items"][value="{extra.pk}"]')).to_be_checked()
        page.locator(f'input[name="items"][value="{extra.pk}"]').uncheck()
        page.locator('select[name="player"]').select_option(str(self.student.pk))
        page.locator('input[name="size"]').fill("1")
        page.locator("#join-button").click()

        deadline = time.time() + 5
        while not held_other and time.time() < deadline:
            page.wait_for_timeout(50)
        self.assertTrue(held_other)
        # Switch to matchmaking while collapsed collection fetch is pending.
        page.locator('select[name="mode"]').select_option("match")
        held_other[0][0].fulfill(response=held_other[0][1])

        self.expect(page).to_have_url(re.compile(r"#room/\d+$"))
        self.assertEqual(page_errors, [])
        self.assertEqual(len(enter_bodies), 1)
        self.assertEqual(enter_bodies[0]["mode"], "invite")
        self.assertEqual(enter_bodies[0]["player"], str(self.student.pk))
        self.assertEqual(enter_bodies[0]["size"], "1")
        self.assertEqual(
            sorted(enter_bodies[0]["items"]), sorted([self.item.pk, other_item.pk])
        )

    def test_upload_errors_format_badges_source_limit_and_mobile_long_key(self):
        import tempfile

        self.open_browser()
        page = self.page(self.live_server_url, 390)
        self.login(page, self.admin)

        # Picker error is localized in zh-CN (not raw English).
        def fail_scope(route):
            if "collection=" in route.request.url:
                route.fulfill(
                    status=400,
                    content_type="application/json",
                    body=json.dumps({"error": "A selected collection is unavailable."}),
                )
                return
            route.continue_()

        page.route("**/api/scope/items*", fail_scope)
        page.evaluate("location.hash = 'study'")
        page.locator("details.scope-items > summary").click()
        self.expect(page.locator(".scope-item-list")).to_contain_text("所选知识集中有一项不可用。")
        page.unroute("**/api/scope/items*")

        # JSON upload errors (missing source_id, non-object source, note type, gloss meaning) localize cleanly in both languages.
        page.evaluate("location.hash = 'admin'")
        page.locator('#import select[name="format"]').select_option("classical")
        for payload_obj, expected_zh, expected_en in (
            (
                {"type": "classical", "translation": {}, "comprehension": {}},
                "请输入有效的篇目 ID（最多 120 个字符）。",
                "Enter a valid source_id (up to 120 characters).",
            ),
            (
                {
                    "type": "classical",
                    "source_id": "bad_src_37",
                    "source": "not-an-object",
                    "translation": {
                        "source_id": "bad_src_37",
                        "category": "古诗词",
                        "title": "X",
                        "units": [{"id": 1, "original": "x", "translation": "y"}],
                    },
                    "comprehension": {
                        "source_id": "bad_src_37",
                        "category": "古诗词",
                        "title": "X",
                        "theme": {"core": "c"},
                    },
                },
                "古诗文 source 必须是对象。",
                "Classical source must be an object.",
            ),
            (
                {
                    "type": "classical",
                    "source_id": "bad_note_37",
                    "translation": {
                        "source_id": "bad_note_37",
                        "category": "古诗词",
                        "title": "X",
                        "units": [
                            {
                                "id": 1,
                                "original": "x",
                                "translation": "y",
                                "notes": [{"explanation": "e"}],
                            }
                        ],
                    },
                    "comprehension": {
                        "source_id": "bad_note_37",
                        "category": "古诗词",
                        "title": "X",
                        "theme": {"core": "c"},
                    },
                },
                "请输入有效的注释类型（最多 64 个字符）。",
                "Enter a valid note type (up to 64 characters).",
            ),
            (
                {
                    "type": "classical",
                    "source_id": "bad_gloss_37",
                    "translation": {
                        "source_id": "bad_gloss_37",
                        "category": "古诗词",
                        "title": "X",
                        "units": [
                            {
                                "id": 1,
                                "original": "x",
                                "translation": "y",
                                "glosses": [{"term": "今宵"}],
                            }
                        ],
                    },
                    "comprehension": {
                        "source_id": "bad_gloss_37",
                        "category": "古诗词",
                        "title": "X",
                        "theme": {"core": "c"},
                    },
                },
                "请输入有效的释义内容（最多 1000 个字符）。",
                "Enter a valid gloss meaning (up to 1000 characters).",
            ),
            (
                {
                    "type": "classical",
                    "source_id": "bad_notes_list_37",
                    "translation": {
                        "source_id": "bad_notes_list_37",
                        "category": "古诗词",
                        "title": "X",
                        "units": [
                            {
                                "id": 1,
                                "original": "x",
                                "translation": "y",
                                "notes": {"type": "典故", "explanation": "e"},
                            }
                        ],
                    },
                    "comprehension": {
                        "source_id": "bad_notes_list_37",
                        "category": "古诗词",
                        "title": "X",
                        "theme": {"core": "c"},
                    },
                },
                "古诗文单元 1 notes 必须是列表。",
                "Classical unit 1 notes must be a list.",
            ),
            (
                {
                    "type": "classical",
                    "source_id": "bad_traits_list_37",
                    "translation": {
                        "source_id": "bad_traits_list_37",
                        "category": "古诗词",
                        "title": "X",
                        "units": [{"id": 1, "original": "x", "translation": "y"}],
                    },
                    "comprehension": {
                        "source_id": "bad_traits_list_37",
                        "category": "古诗词",
                        "title": "X",
                        "characters": [{"name": "甲", "traits": "勇敢"}],
                    },
                },
                "人物 traits 必须是列表。",
                "Character traits must be a list.",
            ),
            (
                {
                    "type": "classical",
                    "source_id": "bad_title_blank_37",
                    "translation": {
                        "source_id": "bad_title_blank_37",
                        "category": "古诗词",
                        "title": "乞巧___",
                        "units": [{"id": 1, "original": "x", "translation": "y"}],
                    },
                    "comprehension": {
                        "source_id": "bad_title_blank_37",
                        "category": "古诗词",
                        "title": "乞巧___",
                        "theme": {"core": "c"},
                    },
                },
                "古诗文标题不能包含「___」填空占位符。",
                "Classical title must not contain '___' blank placeholders.",
            ),
        ):
            with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False, encoding="utf-8") as tmp:
                json.dump(payload_obj, tmp, ensure_ascii=False)
                tmp_path = tmp.name
            self.addCleanup(lambda p=tmp_path: os.path.exists(p) and os.unlink(p))
            page.locator('#import input[type="file"]').set_input_files(tmp_path)
            self.expect(page.locator("#import button.accent")).to_be_enabled()
            page.locator("#import button.accent").click()
            self.expect(page.locator("#notice")).to_contain_text(expected_zh)
            self.switch(page, "en")
            self.expect(page.locator("#notice")).to_contain_text(expected_en)
            self.switch(page, "zh-CN")

        # Passage Source maxlength=120 matches backend on both import and edit.
        page.locator('#import select[name="format"]').select_option("passage")
        self.expect(page.locator('#import input[name="source"]')).to_have_attribute("maxlength", "120")
        page.locator('#import input[name="title"]').fill("源长度测试")
        page.locator('#import input[name="source"]').fill("S" * 120)
        page.locator('#import textarea[name="text"]').fill("第一句，\n第二句。")
        page.locator("#import button.accent").click()
        self.expect(page.locator("#report")).to_contain_text("已将 1 条加入出题队列")
        page.evaluate("location.hash = 'manage'")
        page.locator("details:has(> summary:text('编辑条目')) > summary").first.click()
        self.expect(page.locator('.edit input[name="source"]')).to_have_attribute("maxlength", "120")

        # 64-char target key wraps on 390px mobile and format badges localize.
        long_key = "gloss:" + "a" * 58
        writer = ThreadPoolExecutor(max_workers=1)
        self.addCleanup(writer.shutdown)

        def seed_long_key():
            it = Item.objects.create(
                collection=self.collection,
                kind="classical",
                title="长键测试",
                text="原文",
                payload={"genre": "poem", "source_id": "longkey_37"},
            )
            tgt = Target.objects.create(
                item=it, key=long_key, dimension="theme", question_format="open_qa"
            )
            card = Card.objects.create(
                target=tgt,
                content={
                    "format": "open_qa",
                    "prompt": "问题？",
                    "reference": "答案。",
                    "key_points": [],
                    "explanation": "解释。",
                },
            )
            Feedback.objects.create(
                user=self.student,
                item=it,
                target=tgt,
                scene="study",
                card=card,
                categories=["question"],
                reasons=["unclear_question"],
                categories_csv=",question,",
                reasons_csv=",unclear_question,",
                snapshot={
                    "scene": "study",
                    "target": {
                        "id": tgt.pk,
                        "key": long_key,
                        "dimension": "theme",
                        "question_format": "open_qa",
                    },
                    "content": card.content,
                },
            )
            return it.pk

        it_pk = writer.submit(seed_long_key).result()
        page.reload()
        entry = page.locator(f".entry[data-id='{it_pk}']")
        entry.locator("details.targets-panel > summary").click()
        self.expect(entry.locator(".target-row")).to_contain_text("口答题")
        self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), 390)
        page.evaluate("location.hash = 'feedback'")
        fb_card = page.locator(".fb-card")
        self.expect(fb_card).to_contain_text("口答题")
        self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), 390)
        self.switch(page, "en")
        self.expect(fb_card).to_contain_text("Open Q&A")
        self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), 390)
