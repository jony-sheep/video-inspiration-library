"""Optional real Edge + loopback checks. Run separately from the standard suite."""

import base64
import hashlib
import json
import uuid
import wave

from playwright.sync_api import expect, sync_playwright

from test_relay import LoopbackCase


class BrowserTests(LoopbackCase):
    @classmethod
    def setUpClass(cls):
        engine = sync_playwright().start()
        cls.addClassCleanup(engine.stop)
        cls.browser = engine.chromium.launch(channel="msedge", headless=True)
        cls.addClassCleanup(cls.browser.close)
        print("Edge", cls.browser.version, flush=True)

    def setUp(self):
        super().setUp()
        context = self.browser.new_context(viewport={"width": 390, "height": 844})
        self.addCleanup(context.close)
        page = self.page = context.new_page()
        self.errors = []
        page.on("pageerror", lambda exc: self.errors.append(str(exc)))
        page.set_default_timeout(10000)
        page.goto(self.url + "/start#" + self.code)
        expect(page.locator("#connected")).to_be_visible()
        expect(page.locator("#empty")).to_contain_text("还没有收藏")
        self.assertEqual(page.url, self.url + "/")
        self.state = page.locator("#list .state").first

    def tearDown(self):
        self.assertEqual(self.errors, [])
        self.assertTrue(self.page.evaluate(
            "document.documentElement.scrollWidth <= window.innerWidth"))

    def clip(self, number=0):
        # The browser encodes a few synthetic frames. No microphone, camera or codecs to install.
        encoded = self.page.evaluate("""async number => {
            const canvas = document.createElement('canvas');
            canvas.width = 96;
            canvas.height = 64;
            const ctx = canvas.getContext('2d');
            const stream = canvas.captureStream(20);
            const recorder = new MediaRecorder(stream, {mimeType: 'video/webm;codecs=vp8'});
            const data = new Promise(resolve => recorder.ondataavailable = e => resolve(e.data));
            recorder.start();
            for (let i = 0; i < 8; i++) {
                ctx.fillStyle = i % 2 ? '#226655' : '#ffaa66';
                ctx.fillRect(0, 0, 96, 64);
                ctx.fillStyle = '#fff';
                ctx.fillRect(4 + number * 6, 4, 6, 56);
                await new Promise(resolve => setTimeout(resolve, 75));
            }
            recorder.stop();
            const blob = await data;
            stream.getTracks().forEach(t => t.stop());
            return btoa(String.fromCharCode(...new Uint8Array(await blob.arrayBuffer())));
        }""", number)
        path = self.root / f"配色-{number}.webm"
        path.write_bytes(base64.b64decode(encoded))
        return path

    def play(self, button, tag, parent="#list"):
        self.page.locator(parent).get_by_role("button", name=button).first.click()
        player = self.page.locator("#remotePreview " + tag)
        expect(player).to_be_visible()
        player.evaluate("element => element.play()")
        self.page.wait_for_function(
            "() => document.querySelector('#remotePreview :is(audio,video)')?.currentTime > 0")

    def test_ten_clips_before_archive_worker_starts(self):
        # A1-01 rehearsal only. The relay stays up on loopback throughout.
        page = self.page
        expected = {}
        for i in range(10):
            if i == 5:
                page.reload()
                expect(page.locator("#list article")).to_have_count(5)
            clip = self.clip(i)
            note = f"片段 {i + 1} · 暖色切换"
            page.set_input_files("#file", clip)
            page.fill("#note", note)
            page.click("#send")
            expect(page.locator("#list article")).to_have_count(i + 1)
            card = page.locator("#list article").first
            expect(card.locator(".state")).to_have_text("已收 · 待归档")
            uid = card.locator("details small").first.text_content()
            self.assertNotIn(uid, expected)
            expected[uid] = (note, hashlib.sha256(clip.read_bytes()).hexdigest())
        self.assertFalse((self.root / "archive/receipts").exists())
        for _ in expected:
            self.assertTrue(self.worker.run_once())
        self.assertFalse(self.worker.run_once())
        page.click("#refresh")
        expect(page.locator("#list .archived")).to_have_count(10)
        for uid, (note, sha) in expected.items():
            receipt = json.loads((self.root / "archive/receipts" / (uid + ".json")).read_bytes())
            self.assertEqual((receipt["id"], receipt["note"], receipt["file"]["sha256"]), (uid, note, sha))
            local = self.root / "archive" / receipt["file"]["path"]
            self.assertEqual(hashlib.sha256(local.read_bytes()).hexdigest(), sha)
            self.play("预览", "video", f'article[data-id="{uid}"]')

    def test_link_voice_attach_preview_and_recollect(self):
        page = self.page
        voice = self.root / "备注.wav"
        with wave.open(str(voice), "wb") as audio:
            audio.setparams((1, 2, 8000, 0, "NONE", ""))
            audio.writeframes(bytes(16000))
        clip = self.clip()
        page.fill("#url", "转发 https://example.invalid/scene 看这里")
        page.fill("#note", "保留这段配色")
        page.set_input_files("#voice", voice)
        page.click("#send")
        expect(self.state).to_have_text("仅存链接")
        uid = self.store.recent()[0]["id"]
        self.assertFalse(self.worker.run_once())
        self.play("听语音", "audio")
        page.get_by_role("button", name="补交原片").click()
        page.set_input_files("#file", clip)
        page.click("#send")
        expect(self.state).to_have_text("已收 · 待归档")
        page.locator("#list summary").click()
        self.play("预览", "video")
        preview = page.locator("#remotePreview video").get_attribute("src")
        self.assertTrue(self.worker.run_once())
        expect(self.state).to_have_text("已归档", timeout=10000)
        expect(page.locator("#notice")).to_contain_text("已归档")
        expect(page.locator("#list details")).to_have_attribute("open", "")
        expect(page.locator("#remotePreview video")).to_have_attribute("src", preview)
        receipt = json.loads((self.root / "archive/receipts" / (uid + ".json")).read_bytes())
        self.assertEqual((receipt["url"], receipt["note"]), ("https://example.invalid/scene", "保留这段配色"))
        for slot, source in (("file", clip), ("voice", voice)):
            self.assertEqual((self.root / "archive" / receipt[slot]["path"]).read_bytes(), source.read_bytes())
        page.set_viewport_size({"width": 1280, "height": 900})
        page.set_input_files("#file", clip)
        page.fill("#note", "再看节奏")
        page.click("#send")
        expect(page.locator("#list article")).to_have_count(2)
        self.assertTrue(self.worker.run_once())
        self.assertEqual([r["note"] for r in self.store.recent()], ["再看节奏", "保留这段配色"])
        self.assertEqual(len(list((self.root / "archive/objects").glob("*/*.webm"))), 1)

    def test_lost_final_response_and_same_id_retry(self):
        page = self.page
        clip = self.clip()
        page.set_input_files("#file", clip)

        def drop_response(route):
            response = route.fetch()
            self.assertEqual(response.status, 200)
            route.abort()

        page.route("**/file?offset=0", drop_response, times=1)
        page.click("#send")
        expect(page.locator("#send")).to_contain_text("用原编号重试")
        uid = self.store.recent()[0]["id"]
        self.assertTrue(self.worker.run_once())
        page.route("**/api/inbox", drop_response, times=2)
        for _ in range(2):
            page.click("#send")
            expect(page.locator("#send")).to_contain_text("用原编号重试")
        page.click("#send")
        expect(self.state).to_have_text("已归档")
        self.assertEqual([r["id"] for r in self.store.recent()], [uid])
        self.assertFalse(self.worker.run_once())

    def interrupt(self, path):
        page = self.page
        page.set_input_files("#file", path)
        page.route("**/file?offset=4194304", lambda route: route.abort(), times=1)
        page.click("#send")
        expect(page.locator("#send")).to_contain_text("用原编号重试", timeout=15000)
        item, = self.store.recent()
        self.assertEqual(item["file"]["offset"], 4194304)
        page.reload()
        expect(self.state).to_have_text("待续传")
        page.locator("#list").get_by_role("button", name="继续上传").click()
        return item["id"]

    def test_interrupted_upload_reselect(self):
        path = self.root / "模拟传输.mp4"
        path.write_bytes(bytes(4194304) + b"end")
        uid = self.interrupt(path)
        page = self.page
        expect(page.locator("#list details")).not_to_contain_text("原片 SHA-256")
        page.set_input_files("#file", path)
        offsets = []
        page.on("request", lambda r: offsets.append(r.url.split("?")[-1]) if r.method == "PUT" else None)
        page.click("#send")
        expect(self.state).to_have_text("已收 · 待归档")
        self.assertEqual(offsets, ["offset=4194304"])
        self.assertEqual(self.store.get(uid)["file"]["sha256"], hashlib.sha256(path.read_bytes()).hexdigest())

    def test_receipt_values_and_retry_after_worker_failure(self):
        page = self.page
        page.set_viewport_size({"width": 320, "height": 800})
        path = self.clip()
        page.set_input_files("#file", path)
        page.click("#send")
        expect(self.state).to_have_text("已收 · 待归档")
        item, = self.store.recent()
        uid = item["id"]
        page.locator("#list summary").click()
        details = page.locator("#list details")
        expect(details.locator(".identifier")).to_have_text([uid, hashlib.sha256(path.read_bytes()).hexdigest()])
        # Keep the OS clipboard untouched while checking both copy actions.
        page.evaluate("""() => Object.defineProperty(navigator, 'clipboard', {
          value: {writeText: async value => { window.copied = value; }}
        })""")
        for label, expected in [("复制完整编号", uid), ("复制校验值", item["file"]["sha256"])]:
            details.get_by_role("button", name=label).click()
            self.assertEqual(page.evaluate("window.copied"), expected)
        for _ in range(3):
            job = self.store.claim()
            self.store.finish(uid, {"lease": job["lease"], "reason": "checksum"}, False)
            self.now += 200
        page.click("#refresh")
        expect(self.state).to_have_text("处理失败")
        expect(page.locator("#list")).to_contain_text("文件校验失败")
        page.get_by_role("button", name="重新处理").click()
        expect(self.state).to_have_text("已收 · 待归档")
        self.assertTrue(self.worker.run_once())
        page.click("#refresh")
        expect(self.state).to_have_text("已归档")
        expect(details).to_have_attribute("open", "")

    def test_large_reselect_checks_every_chunk_and_resumes_twice(self):
        page = self.page
        path = self.root / "同名.mp4"
        with path.open("wb") as f:
            f.truncate(33 * 1024 * 1024)
        other = self.root / "other" / path.name
        other.parent.mkdir()
        with other.open("wb") as f:
            f.seek(path.stat().st_size - 1)
            f.write(b"x")
        uid = self.interrupt(path)
        offsets = []
        page.on("request", lambda r: offsets.append(r.url.split("?")[-1]) if r.method == "PUT" else None)
        page.set_input_files("#file", other)
        page.click("#send")
        expect(page.locator("#notice")).to_contain_text("请重新选择原文件")
        self.assertEqual(offsets, [])
        page.set_input_files("#file", path)
        page.route("**/file?offset=8388608", lambda route: route.abort(), times=1)
        page.click("#send")
        expect(page.locator("#send")).to_contain_text("用原编号重试")
        self.assertEqual(self.store.get(uid)["file"]["offset"], 8388608)
        page.click("#send")
        expect(self.state).to_have_text("已收 · 待归档", timeout=20000)
        self.assertEqual(offsets, ["offset=" + str(i * 4194304) for i in (1, 2, 2, 3, 4, 5, 6, 7, 8)])
        self.assertTrue(self.worker.run_once())
        with path.open("rb") as f:
            sha = hashlib.file_digest(f, "sha256").hexdigest()
        self.assertEqual(self.store.get(uid)["file"]["sha256"], sha)
        self.assertTrue((self.root / "archive/objects" / sha[:2] / (sha + ".mp4")).is_file())
        expect(page.locator("#list details")).to_contain_text("超过 32 MB")

    def test_preview_rejects_damaged_bytes(self):
        page = self.page
        path = self.clip()
        page.set_input_files("#file", path)
        page.click("#send")
        expect(self.state).to_have_text("已收 · 待归档")
        stored, = self.store.files.iterdir()
        stored.write_bytes(bytes(path.stat().st_size))
        page.locator("#list").get_by_role("button", name="预览").click()
        expect(page.locator("#remotePreview")).to_contain_text("无法通过文件校验")
        expect(page.locator("#remotePreview video")).to_have_count(0)

    def test_receipt_lookup_outside_recent_and_logout(self):
        page = self.page
        page.set_viewport_size({"width": 320, "height": 760})
        uid = str(uuid.uuid4())
        self.store.create({"id": uid, "url": "https://example.invalid/first", "note": "第一条"})
        for _ in range(100):
            self.store.create({"id": str(uuid.uuid4()), "url": "https://example.invalid/later"})
        page.click("#refresh")
        expect(page.locator("#list article")).to_have_count(100)
        expect(page.locator("#list")).not_to_contain_text("第一条")
        page.click("#find")
        page.fill("#receiptId", str(uuid.uuid4()))
        page.click("#lookup button")
        expect(page.locator("#listNotice")).to_contain_text("没有这个收件编号")
        page.fill("#receiptId", uid)
        page.click("#lookup button")
        expect(page.locator("#list article")).to_have_count(1)
        expect(page.locator("#list")).to_contain_text("第一条")
        self.assertTrue(page.evaluate("document.documentElement.scrollWidth <= window.innerWidth"))
        page.click("#logout")
        expect(page.locator("#list article")).to_have_count(0)
        expect(page.locator("#receiptId")).to_have_value("")
        expect(page.locator("#find")).to_be_disabled()

    def test_invalid_replacement_and_rejected_registration_preserve_form(self):
        page = self.page
        page.set_input_files("#file", self.clip())
        page.set_input_files("#file", {"name": "bad.txt", "mimeType": "text/plain", "buffer": b"x"})
        expect(page.locator("#fileTitle")).to_have_text("选择视频或图片")
        page.click("#send")
        expect(page.locator("#notice")).to_contain_text("请选择文件")
        self.assertEqual(self.store.recent(), [])
        page.fill("#url", "https://example.invalid/bad\\path")
        page.fill("#note", "保留备注")
        page.click("#send")
        expect(page.locator("#notice")).to_contain_text("请填写有效")
        expect(page.locator("#url")).to_be_enabled()
        page.fill("#url", "https://example.invalid/fixed")
        page.click("#send")
        expect(self.state).to_have_text("仅存链接")
        expect(page.locator("#list")).to_contain_text("保留备注")
