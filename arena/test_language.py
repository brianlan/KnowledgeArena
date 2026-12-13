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
from django.test import Client, TestCase, override_settings
from django.utils import timezone

from . import ai
from .models import (
    Card,
    Collection,
    Duel,
    Feedback,
    Item,
    LanguagePreference,
    Round,
    Submission,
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
        for name in ("feedback.js", "study.js", "admin.js", "app.js"):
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
        Card.objects.create(item=self.item, content=self.content)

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
        with patch("arena.ai.judge", return_value=["complete"]) as judge:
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
            item=poem,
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
            item=untitled,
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
                item=item, content={**self.content, "prompt": f"Say {i} ___ aloud."}
            )
        self.open_browser()
        page = self.page(self.live_server_url, 390)
        self.login(page, self.student)
        page.locator("nav [href='#study']").click()
        count = page.locator("#setup [name=count]")
        self.expect(count).to_have_value("20")
        count.fill("3")
        self.switch(page, "zh-CN")
        self.expect(page.locator("p.muted")).to_have_text(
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
        with patch("arena.ai.judge", side_effect=ai.ModelError("unavailable")):
            page.locator("#speak").click()
            self.expect(page.locator("#speak")).to_have_text("重新判题")
        self.expect(page.locator("#cancel-recording")).to_be_hidden()
        self.expect(page.locator("#forgot")).to_be_visible()
        self.expect(page.locator("#forgot")).to_be_enabled()
        self.expect(page.locator("#skip")).to_be_visible()
        self.expect(page.locator("#skip")).to_be_enabled()

    def test_duel_generation_progress_updates_and_survives_reload(self):
        duel = Duel.objects.create(
            a=self.admin,
            b=self.student,
            scope=[self.collection.pk],
            size=2,
            mode="invite",
            state="generating",
        )
        first = Round.objects.create(duel=duel, number=1, item=self.item)
        item = Item.objects.create(
            collection=self.collection, kind="knowledge", text="Another fact"
        )
        last = Round.objects.create(duel=duel, number=2, item=item)
        # Playwright runs an event loop in this thread; ORM writes need another thread.
        writer = ThreadPoolExecutor(max_workers=1)
        self.addCleanup(writer.shutdown)
        self.open_browser()
        page = self.page(self.live_server_url, 320)
        self.login(page, self.student)
        page.evaluate("id => location.hash = 'room/' + id", duel.pk)
        progress = page.get_by_role("progressbar")
        percentage = page.locator(".study-card strong")
        self.expect(progress).to_have_accessible_name("已生成 0 / 2 道题")
        self.expect(progress).to_have_attribute("aria-valuenow", "0")
        self.expect(progress).to_have_attribute("aria-valuemax", "2")
        self.expect(percentage).to_have_text("0%")
        writer.submit(Round.objects.filter(pk=first.pk).update, content=self.content).result()
        self.expect(progress).to_have_accessible_name("已生成 1 / 2 道题")
        self.expect(progress).to_have_attribute("aria-valuenow", "1")
        self.expect(percentage).to_have_text("50%")
        page.reload()
        self.expect(progress).to_have_attribute("aria-valuenow", "1")
        self.switch(page, "en")
        self.expect(progress).to_have_accessible_name("1 of 2 fresh questions ready.")
        self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), 320)
        writer.submit(Round.objects.filter(pk=last.pk).update, content=self.content).result()
        writer.submit(Duel.objects.filter(pk=duel.pk).update, state="ready").result()
        self.expect(page.locator("#ready")).to_be_visible()
        self.expect(progress).to_have_count(0)

    def test_each_player_can_switch_during_a_duel(self):
        duel = Duel.objects.create(
            a=self.admin,
            b=self.student,
            scope=[self.collection.pk],
            size=1,
            mode="invite",
            state="ready",
        )
        Round.objects.create(duel=duel, number=1, item=self.item, content=self.content)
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
        with patch("arena.ai.judge", return_value=["complete"]) as judge:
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
            item=second_item,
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

        with patch("arena.ai.judge", return_value=["complete"]) as judge:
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
            duel=duel, number=1, item=self.item, content=self.content
        )
        Round.objects.create(
            duel=duel, number=2, item=second_item, content=second_content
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

        with patch("arena.ai.judge", return_value=["complete"]) as judge:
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
            item=second_item,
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
        with patch("arena.ai.judge", return_value=["complete"]) as judge:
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
            duel=duel, number=1, item=self.item, content=self.content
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
            duel=duel, number=1, item=self.item, content=self.content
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

        with patch("arena.ai.judge", return_value=["complete"]) as judge:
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
            duel=duel, number=1, item=self.item, content=self.content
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
        Round.objects.create(duel=duel, number=1, item=self.item, content=self.content)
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
        Card.objects.filter(item=self.item).update(content=two_blank_content)
        self.open_browser()
        first = self.page(self.live_server_url, 1280)
        self.login(first, self.admin)
        second = self.page(self.live_server_url.replace("localhost", "127.0.0.1"), 320)
        self.login(second, self.student)

        # Verify updated lobby scoring copy in zh-CN and en on narrow 320px viewport.
        second.locator("nav [href='#arena']").click()
        self.expect(second.locator(".columns")).to_contain_text(
            "按计入罚时后的最早停录时间决出这一分：知识点题半对加罚 3 秒，篇目题须全部答对才能得分。"
        )
        self.assertLessEqual(second.evaluate("document.documentElement.scrollWidth"), 320)
        self.switch(second, "en")
        self.expect(second.locator(".columns")).to_contain_text(
            "The earliest adjusted stop time wins the point: partial knowledge answers add a 3s penalty, while passages require a complete answer."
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
            item=self.item,
            content=two_blank_content,
        ).result()
        for p in (first, second):
            self.install_mic_hooks(p)
            p.evaluate("id => location.hash = 'room/' + id", duel.pk)
            self.expect(p.locator("#speak")).to_be_visible()

        with patch("arena.ai.judge", return_value=["complete", "partial"]) as judge_a:
            first.locator("#speak").click()
            self.expect(first.locator("#finish")).to_be_visible()
            first.locator("#finish").click()
            self.expect(first.locator(".badge")).to_have_text("答案已收到，正在等待结果")
            judge_a.assert_called_once()

        # Opponent can still answer within the +3s window and overtake with a complete answer.
        self.expect(second.locator("#speak")).to_be_enabled()
        with patch("arena.ai.judge", return_value=["complete", "complete"]) as judge_b:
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

        # Reveal transitions to finished and preserves the note in Last round details.
        writer.submit(
            lambda: Duel.objects.filter(pk=duel.pk).update(
                clock=timezone.now() - timedelta(seconds=1)
            )
        ).result()
        self.expect(first.locator(".study-card details summary")).to_have_text("Last round")
        first.locator(".study-card details summary").click()
        self.expect(first.locator(".study-card details")).to_contain_text(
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
            item=self.item,
            content=two_blank_content,
        ).result()
        for p in (first, second):
            p.evaluate("id => location.hash = 'room/' + id", duel2.pk)
            self.expect(p.locator("#speak")).to_be_visible()

        with patch("arena.ai.judge", return_value=["partial", "complete"]) as judge_a:
            first.locator("#speak").click()
            self.expect(first.locator("#finish")).to_be_visible()
            first.locator("#finish").click()
            self.expect(first.locator(".badge")).to_have_text(
                "Answer received · waiting for the result"
            )
            judge_a.assert_called_once()
        with patch("arena.ai.judge", return_value=["complete", "incorrect"]) as judge_b:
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
            item=self.item,
            content=two_blank_content,
        ).result()
        for p in (first, second):
            p.evaluate("id => location.hash = 'room/' + id", duel3.pk)
            self.expect(p.locator("#speak")).to_be_visible()

        with patch("arena.ai.judge", return_value=["complete", "partial"]) as judge_a:
            first.locator("#speak").click()
            self.expect(first.locator("#finish")).to_be_visible()
            first.locator("#finish").click()
            self.expect(first.locator(".badge")).to_have_text("答案已收到，正在等待结果")
            judge_a.assert_called_once()
        with patch("arena.ai.judge", side_effect=ai.ModelError("unavailable")) as judge_b:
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
            item=second,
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
        with patch("arena.ai.judge", return_value=["complete"]):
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
            item=second,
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
            item=second,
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
        with patch("arena.ai.judge", return_value=["complete"]):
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
                card=Card.objects.get(item=self.item),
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
            item=long_item,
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
        with patch("arena.ai.judge", return_value=["complete"]):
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
            card = Card.objects.create(item=item, content=self.content)
            duel = Duel.objects.create(
                a=self.admin, b=self.student, scope=[1], size=1, mode="invite"
            )
            turn = Round.objects.create(duel=duel, number=1, item=item)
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
            card = Card.objects.create(item=item, content=self.content)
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
            card = Card.objects.create(item=item, content=self.content)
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
        card = self.item.cards.first()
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
        card = self.item.cards.first()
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
