import os
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from unittest import skipUnless
from unittest.mock import patch

from django.contrib.auth.models import User
from django.contrib.staticfiles.testing import StaticLiveServerTestCase
from django.test import Client, TestCase, override_settings
from django.utils import timezone

from .models import Card, Collection, Duel, Item, LanguagePreference, Round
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
        page.locator("#speak").click()
        self.expect(page.locator("#record-state")).to_have_text("正在录音…")
        self.switch(page, "en")
        self.expect(page.locator("#speak")).to_have_text("Stop & submit")
        self.expect(page.locator("#skip")).to_be_disabled()
        with patch("arena.ai.judge", return_value=["complete"]) as judge:
            page.locator("#speak").click()
            self.expect(page.locator(".answers")).to_be_visible()
            judge.assert_called_once()
        self.switch(page, "zh-CN")
        self.expect(page.locator(".study-card .badge")).to_contain_text("回忆")
        self.expect(page.locator(".answers h3").first).to_have_text("答案")
        self.expect(page.locator(".answers li")).to_contain_text("Ready")
        self.expect(page.locator(".answers .source")).to_have_text("Sign in")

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
        self.switch(first, "zh-CN")
        self.expect(first.locator("#finish")).to_have_text("结束并提交")
        self.expect(first.locator("#clock")).to_contain_text("秒")
        self.expect(first.locator(".study-card > p").first).to_have_text("Library")
        self.switch(second, "en")
        self.expect(second.locator("#speak")).to_have_text("Speak")
        self.expect(second.locator(".study-card > p").first).to_have_text("Library")
        self.assertEqual(
            first.locator(".question").inner_text(),
            second.locator(".question").inner_text(),
        )
        self.assertEqual(first.request.get(endpoint).json()["deadline"], deadline)
        with patch("arena.ai.judge", return_value=["complete"]):
            first.locator("#finish").click()
            self.expect(first.locator(".answers")).to_be_visible()
        self.expect(first.locator(".answers .source")).to_have_text("Sign in")
        self.expect(second.locator(".answers h3").first).to_have_text("Answers")

    def test_long_collection_name_wraps_on_narrow_duel_card(self):
        long_name = "FoundationsOfCellAndMolecularBiologyAndGenetics"
        collection = Collection.objects.create(name=long_name)
        item = Item.objects.create(
            collection=collection,
            kind="knowledge",
            title="Hidden title",
            text="Ready",
        )
        duel = Duel.objects.create(
            a=self.admin,
            b=self.student,
            scope=[collection.pk],
            size=1,
            mode="invite",
            state="playing",
            ready_a=True,
            ready_b=True,
            clock=timezone.now() - timedelta(seconds=1),
        )
        Round.objects.create(duel=duel, number=1, item=item, content=self.content)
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
