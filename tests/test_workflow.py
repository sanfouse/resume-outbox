import io
import json
import tempfile
import time
import unittest
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
from docx import Document
from lxml import html
from pypdf import PdfWriter
from telethon import errors, types

from app.content import Analysis, DeepSeek, matches, resume_text, verified_target
from app.engine import Engine
from app.store import Store
from app.telegram import Post, Telegram, read_post
from app.web import make_app


def vacancy(target="@hiring_team", evidence="Писать @hiring_team"):
    return Analysis(
        vacancy=True,
        title="Go-разработчик",
        route="telegram",
        target=target,
        evidence=evidence,
        letter="Здравствуйте! Я пишу на Go. Прикладываю резюме.",
        reason="Резюме просят прислать в личку.",
    )


class FakeTelegram:
    qr_number = 0

    def __init__(self):
        self.user, self.state, self.error, self.client = "Тест", "ready", "", True
        self.feed, self.sent = [], []
        self.failure = None

    async def source(self, value):
        return -1000000000123, "Вакансии", "jobs_test"

    async def dialogs(self):
        return [(-1000000000123, "Вакансии")]

    async def posts(self, source):
        for post in self.feed:
            if post.id > source["cursor"]:
                yield post

    async def prepare(self, target, filename, original):
        return SimpleNamespace(id=22 if target == "me" else 333), (filename, original)

    async def deliver(self, peer, media, letter, random_id):
        if self.failure:
            raise self.failure
        self.sent.append((peer.id, media, letter, random_id))

    async def close(self):
        pass


def docx_bytes():
    buf = io.BytesIO()
    doc = Document()
    doc.add_paragraph("Разрабатываю сервисы на Go.")
    doc.add_table(rows=1, cols=1).cell(0, 0).text = "PostgreSQL"
    doc.save(buf)
    return buf.getvalue()


class ContentTests(unittest.TestCase):
    def test_local_filter(self):
        self.assertTrue(
            matches("Backend: нужен GOLANG!", "Go | Golang\nBackend", "Офис")
        )
        for text in ("Google Backend", "Go", "Go Backend офис", "Go Backend_office"):
            self.assertFalse(matches(text, "Go | Golang\nBackend", "Офис"))
        self.assertTrue(matches("C++ и .NET", "C++\n.NET", ""))

    def test_literal_contact_and_hidden_link(self):
        post = types.Message(
            id=44,
            peer_id=types.PeerChannel(123),
            date=datetime.now(UTC),
            from_id=types.PeerUser(599),
            message="🔥 Go: отклик",
            entities=[
                types.MessageEntityTextUrl(
                    offset=7, length=6, url="https://t.me/hiring_team"
                )
            ],
        )
        out = read_post(post, {"id": -1000000000123, "username": None})
        self.assertIn("отклик → https://t.me/hiring_team", out.text)
        self.assertEqual(out.url, "https://t.me/c/123/44")
        self.assertEqual(
            verified_target(out.text, 599, vacancy(evidence=out.text.splitlines()[-1])),
            "@hiring_team",
        )
        for text in (
            "Писать @hiring_team или @second_hr",
            "Писать jobs@example.com",
            "Писать @hiring_teams",
        ):
            self.assertEqual(verified_target(text, None, vacancy()), "")
        self.assertEqual(
            verified_target("Писать @hiring_team", None, vacancy("@invented")), ""
        )

    def test_company_and_source_mentions_are_not_application_contacts(self):
        for snippet, target in (
            ("Писать @hiring_team", "@hiring_team"),
            ("Резюме сюда → https://t.me/Hiring_Team", "https://t.me/Hiring_Team"),
            ("Telegram: Hiring_Team", "Hiring_Team"),
            ("Откликнуться → tg://resolve?domain=Hiring_Team", "@hiring_team"),
        ):
            with self.subTest(snippet=snippet):
                post = f"Новости @source_channel. Вакансия Go. {snippet}, наш канал @employer_jobs"
                self.assertEqual(
                    verified_target(post, None, vacancy(target, snippet)),
                    "@hiring_team",
                )
                self.assertEqual(
                    verified_target(
                        post,
                        None,
                        vacancy("@source_channel", "Новости @source_channel"),
                    ),
                    "",
                )
        for other in (" или @another_hr", "\n@another_hr", "\nРезюме: @another_hr"):
            self.assertEqual(
                verified_target("Писать @hiring_team" + other, None, vacancy()), ""
            )

    def test_author_needs_clear_instruction_and_identity(self):
        a = vacancy().model_copy(
            update={"route": "author", "target": "", "evidence": "Пишите мне в личку"}
        )
        self.assertEqual(verified_target(a.evidence, 1234, a), "id:1234")
        self.assertEqual(verified_target(a.evidence, None, a), "")
        self.assertEqual(verified_target("Ищем инженера", 1234, a), "")

    def test_resume_formats(self):
        self.assertIn("PostgreSQL", resume_text("Кандидат.docx", docx_bytes()))
        buf = io.BytesIO()
        writer = PdfWriter()
        writer.add_blank_page(width=100, height=100)
        writer.write(buf)
        self.assertEqual(resume_text("Скан.pdf", buf.getvalue()), "")
        with self.assertRaises(ValueError):
            resume_text("file.pdf", b"invalid")


class Workflow(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        self.tg = FakeTelegram()
        self.ai = DeepSeek("test", "test-model")
        await self.ai.client.aclose()
        self.requests, self.answers = [], []

        def deepseek(request):
            data = json.loads(request.content)
            self.requests.append(json.loads(data["messages"][1]["content"]))
            value = self.answers.pop(0) if self.answers else vacancy().model_dump_json()
            return httpx.Response(
                200, json={"choices": [{"message": {"content": value}}]}
            )

        self.ai.client = httpx.AsyncClient(transport=httpx.MockTransport(deepseek))
        self.app = make_app(self.folder, (self.tg, self.ai))
        self.lifespan = self.app.router.lifespan_context(self.app)
        with patch.object(Engine, "start"):
            await self.lifespan.__aenter__()
        self.e = self.app.state.engine
        self.db = self.e.db
        self.http = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.app), base_url="http://localhost"
        )
        self.original = docx_bytes()
        self.http.headers["x-local-token"] = self.app.state.token
        await self.setup_inputs()

    async def asyncTearDown(self):
        await self.http.aclose()
        await self.lifespan.__aexit__(None, None, None)

    async def send(self, path, **kwargs):
        r = await self.http.post(path, **kwargs)
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()

    async def setup_inputs(self):
        await self.send("/resume/upload", files={"file": ("Опыт.docx", self.original)})
        self.assertIsNone(self.db.settings()["resume"])
        preview = (await self.http.get("/panel/resume")).text
        self.assertIn("Разрабатываю сервисы на Go.", preview)
        await self.send(
            "/resume/confirm",
            data={
                "id": self.db.settings()["preview"],
                "text": "Мой проверенный опыт Go",
            },
        )
        await self.send("/sources", data={"refs": "@jobs_test\n@jobs_test"})
        await self.send(
            "/filters", data={"required": "Go | Golang", "excluded": "стажировка"}
        )

    def post(self, n=1, text="Нужен Go. Писать @hiring_team", age=0):
        return Post(
            n,
            datetime.fromtimestamp(time.time() - age, UTC),
            text,
            "https://t.me/jobs_test/" + str(n),
            100,
        )

    async def scan(self, posts):
        self.tg.feed = posts
        await self.send("/scan")
        await self.e.scan_if_due()
        while await self.e.analyze_one():
            pass

    async def test_manual_e2e_and_idempotency(self):
        await self.scan(
            [
                self.post(age=4 * 86400),
                self.post(2, "Нужен Google эксперт"),
                self.post(3, "Go стажировка"),
                self.post(4),
            ]
        )
        self.assertEqual(
            self.requests,
            [{"post": self.tg.feed[-1].text, "resume": "Мой проверенный опыт Go"}],
        )
        self.assertEqual(self.db.settings()["auto_since"], 0)
        self.assertEqual(self.db.one("SELECT cursor FROM sources")[0], 4)
        self.assertEqual(self.db.one("SELECT count(*) FROM jobs")[0], 0)
        await self.send(
            "/items/1/edit",
            data={"target": "@other_hr", "letter": "Добрый день! Моё резюме."},
        )
        for kind in ["test", "apply", "apply"]:
            await self.send("/queue/" + kind, data={"item": "1"})
        self.assertTrue(await self.e.send_one())
        self.assertTrue(await self.e.send_one())
        self.assertFalse(await self.e.send_one())
        self.assertEqual(
            [x[:3] for x in self.tg.sent],
            [
                (p, ("Опыт.docx", self.original), "Добрый день! Моё резюме.")
                for p in [22, 333]
            ],
        )
        await self.scan(self.tg.feed)
        self.assertEqual(len(self.requests), 1)
        self.assertIn("Моё резюме.", (await self.http.get("/?tab=sent")).text)

    async def test_auto_ambiguity_discussion_and_activation(self):
        await self.send("/mode/auto", data={"enabled": "1"})
        normal = self.post(2)
        multiple = self.post(3, "Go. Писать @hiring_team или @second_hr")
        self.answers = [vacancy().model_dump_json()] * 3 + [
            vacancy().model_copy(update={"vacancy": False}).model_dump_json()
        ]
        await self.scan(
            [self.post(age=90), normal, multiple, self.post(4, "Кто любит Go?")]
        )
        self.assertEqual(len(self.requests), 4)
        self.assertEqual([j["item"] for j in self.db.all("SELECT * FROM jobs")], [2])
        self.assertEqual(self.db.one("SELECT target FROM items WHERE id=3")[0], "")
        self.assertEqual(
            self.db.one("SELECT state FROM items WHERE id=4")[0], "ignored"
        )
        await self.send("/mode/auto", data={"enabled": "0"})
        self.assertFalse(await self.e.send_one())
        self.assertEqual(self.db.counts()["queue"], 3)

    async def test_private_delivery_uses_recruiter_peer_not_source(self):
        await self.send("/mode/auto", data={"enabled": "1"})
        await self.scan(
            [self.post(text="Канал @jobs_channel. Нужен Go. Писать @hiring_team")]
        )
        tg = Telegram(self.folder, "", "")
        tg.user = "Кандидат"
        tg.client = AsyncMock()
        recruiter = types.User(id=105, first_name="HR", access_hash=17)
        tg.client.get_entity.return_value = recruiter
        tg.client.upload_file.return_value = types.InputFile(5, 1, "Опыт.docx", "hash")
        with patch.object(self.e, "tg", tg):
            await self.e.send_one()
        tg.client.get_entity.assert_awaited_once_with("@hiring_team")
        request = tg.client.await_args.args[0]
        self.assertIs(request.peer, recruiter)
        self.assertIsNone(request.reply_to)
        self.assertEqual(request.message, vacancy().letter)
        self.assertEqual(request.media.attributes[0].file_name, "Опыт.docx")
        self.assertEqual(self.db.counts()["sent"], 1)

    async def test_find_contact_in_existing_draft_preserves_letter(self):
        self.answers = [
            vacancy().model_copy(update={"route": "review"}).model_dump_json()
        ]
        await self.scan(
            [self.post(text="Go. Писать @hiring_team. Наш канал @jobs_channel")]
        )
        await self.send(
            "/items/1/edit", data={"target": "", "letter": "Моё готовое письмо."}
        )
        await self.send("/items/1/find-contact")
        row = self.db.one("SELECT target,letter,evidence FROM items")
        self.assertEqual(
            tuple(row), ("@hiring_team", "Моё готовое письмо.", "Писать @hiring_team")
        )
        self.assertEqual(self.db.one("SELECT count(*) FROM jobs")[0], 0)
        self.assertEqual(
            (await self.http.post("/items/1/find-contact")).status_code, 400
        )

    async def test_status_filter_counts_pages_and_delivery_state(self):
        await self.scan([self.post(n) for n in range(1, 35)])
        self.e.queue([1, 2], "apply")
        self.db.run("UPDATE jobs SET state='failed' WHERE item=2")
        self.e.queue([3], "test")
        self.db.run("UPDATE jobs SET state='sent' WHERE kind='test'")
        page = html.fromstring(
            (await self.http.get("/?tab=queue&status=failed&status=queued&page=2")).text
        )
        self.assertEqual(set(page.xpath("//article/@data-id")), {"1", "2"})
        self.assertEqual(page.xpath("//nav[@class='pagination']"), [])
        self.assertEqual(page.xpath("//a[@aria-current='page']/b/text()"), ["34"])
        self.assertEqual(
            set(page.xpath("//input[@name='status' and @checked]/@value")),
            {"queued", "failed"},
        )

        page = html.fromstring(
            (await self.http.get("/?tab=queue&status=draft&status=failed")).text
        )
        self.assertEqual(len(page.xpath("//article")), 30)
        next_link = page.xpath("//nav[@class='pagination']/a/@href")[0]
        second = html.fromstring((await self.http.get(next_link)).text)
        self.assertEqual(set(second.xpath("//article/@data-id")), {"2", "3", "4"})
        self.assertEqual(
            set(second.xpath("//input[@name='status' and @checked]/@value")),
            {"draft", "failed"},
        )
        empty = await self.http.get("/?status=unknown")
        self.assertIn("Нет откликов с выбранными статусами", empty.text)
        self.assertNotIn("Подготовьте первый отклик", empty.text)
        self.db.run("UPDATE jobs SET state='sent' WHERE item=1 AND kind='apply'")
        self.assertFalse(
            html.fromstring((await self.http.get("/?status=queued")).text).xpath(
                "//article"
            )
        )
        sent = html.fromstring((await self.http.get("/?tab=sent&status=draft")).text)
        self.assertEqual(sent.xpath("//article/@data-id"), ["1"])

    async def test_flood_unknown_and_restart(self):
        await self.scan([self.post()])
        await self.send("/queue/apply", data={"item": "1"})
        random_id = self.db.one("SELECT random_id FROM jobs")[0]
        self.tg.failure = errors.FloodWaitError(None, capture=17)
        await self.e.send_one()
        self.assertEqual(self.db.one("SELECT state FROM jobs")[0], "queued")
        self.assertGreater(self.db.settings()["flood_until"], time.time() + 15)
        self.assertFalse(await self.e.send_one())
        self.db.run("UPDATE settings SET flood_until=0")
        self.tg.failure = TimeoutError()
        await self.e.send_one()
        self.assertEqual(self.db.one("SELECT state FROM jobs")[0], "unknown")
        await self.send("/queue/apply", data={"item": "1"})
        self.assertFalse(await self.e.send_one())
        self.db.run("UPDATE jobs SET state='sending'")
        self.db.conn.close()
        self.db = self.e.db = Store(self.folder)
        self.assertEqual(
            tuple(self.db.one("SELECT state,random_id FROM jobs")),
            ("unknown", random_id),
        )
        await self.send("/items/1/confirm")
        self.assertEqual(self.db.counts()["sent"], 1)

    async def test_empty_ai_retry_and_checked_document_version(self):
        self.answers = [" ", ""]
        await self.scan([self.post()])
        self.assertEqual(self.db.one("SELECT state FROM items")[0], "analysis_error")
        await self.send("/items/1/retry")
        await self.e.analyze_one()
        self.assertEqual(self.db.one("SELECT state FROM items")[0], "draft")
        await self.send(
            "/resume/confirm",
            data={"id": self.db.settings()["resume"], "text": "Новый профиль"},
        )
        self.assertEqual(
            self.db.one("SELECT r.text FROM resumes r JOIN items i ON i.resume=r.id")[
                0
            ],
            "Мой проверенный опыт Go",
        )
        await self.send("/items/1/skip")
        self.assertEqual(self.db.counts()["skipped"], 1)

    async def test_background_interval_auto_delivery_and_manual_form(self):
        await self.send("/mode/auto", data={"enabled": "1"})
        await self.send("/mode/background", data={"enabled": "1"})
        self.tg.feed = [
            self.post(),
            self.post(2, "Go. Писать @hiring_team. Анкета: https://forms.gle/abc"),
        ]
        self.assertTrue(await self.e.scan_if_due())
        self.assertFalse(await self.e.scan_if_due())
        while await self.e.analyze_one():
            pass
        self.assertTrue(await self.e.send_one())
        self.assertFalse(await self.e.send_one())
        self.assertEqual(self.db.counts(), {"queue": 1, "sent": 1, "skipped": 0})
        self.assertEqual(self.db.one("SELECT target FROM items WHERE msg=2")[0], "")
        self.db.run("UPDATE settings SET last_scan=?", (time.time() - 301,))
        self.assertTrue(await self.e.scan_if_due())
        self.assertEqual(len(self.requests), 2)

    async def test_cancel_automatic_job_while_uploading(self):
        await self.send("/mode/auto", data={"enabled": "1"})
        await self.scan([self.post()])
        prepare = self.tg.prepare

        async def cancel_during_upload(*args):
            await self.send("/mode/auto", data={"enabled": "0"})
            await self.send("/queue/test", data={"item": "1"})
            return await prepare(*args)

        with patch.object(self.tg, "prepare", cancel_during_upload):
            await self.e.send_one()
        self.assertEqual(self.tg.sent, [])
        await self.e.send_one()
        self.assertEqual([entry[0] for entry in self.tg.sent], [22])

    async def test_account_ui_and_local_access(self):
        self.assertEqual((await self.http.get("/panel/account")).status_code, 200)
        self.assertEqual(
            (
                await self.http.get("/health", headers={"Host": "untrusted.example"})
            ).status_code,
            400,
        )
        self.assertEqual(
            (await self.http.post("/scan", headers={"x-local-token": ""})).status_code,
            403,
        )
        self.assertEqual(len((await self.send("/dialogs"))["dialogs"]), 1)


class TelegramWireTests(unittest.IsolatedAsyncioTestCase):
    async def test_qr_login_two_factor_and_expiration(self):
        tg = Telegram(Path("."), "", "")
        client = AsyncMock()
        tg.client = client
        client.is_connected = lambda: True
        client.get_me.return_value = None
        qr = SimpleNamespace(
            url="tg://login?token=test",
            wait=AsyncMock(side_effect=errors.SessionPasswordNeededError(None)),
        )
        client.qr_login.return_value = qr
        await tg.start_qr()
        self.assertTrue(tg.qr_image.startswith("data:image/svg+xml;base64,"))
        await tg.login_task
        self.assertEqual(tg.state, "password")
        client.sign_in.return_value = types.User(id=1, first_name="Автор")
        await tg.password("test")
        self.assertEqual((tg.state, tg.user), ("ready", "Автор"))
        tg.state, tg.user = "offline", ""
        qr.wait.side_effect = TimeoutError()
        await tg.start_qr()
        await tg.login_task
        self.assertEqual(tg.state, "expired")
        self.assertFalse(tg.qr_image)
        self.assertEqual(tg.qr_number, 2)

    async def test_attachment_and_caption_one_api_call(self):
        tg = Telegram(Path("."), "", "")
        user = types.User(id=1005, first_name="HR", access_hash=5)
        client = AsyncMock()
        tg.client = client
        client.get_entity.return_value = user
        client.upload_file.return_value = types.InputFile(4, 1, "Резюме.pdf", "hash")
        peer, media = await tg.prepare("@real_hr", "Резюме.pdf", b"original")
        await tg.deliver(peer, media, "Здравствуйте!", 123456)
        client.upload_file.assert_awaited_once_with(b"original", file_name="Резюме.pdf")
        request = client.await_args.args[0]
        self.assertEqual(
            (request.message, request.random_id), ("Здравствуйте!", 123456)
        )
        self.assertEqual(request.media.attributes[0].file_name, "Резюме.pdf")
        client.get_entity.return_value = types.User(id=43, bot=True)
        with self.assertRaises(ValueError):
            await tg.recipient("@somebot")
