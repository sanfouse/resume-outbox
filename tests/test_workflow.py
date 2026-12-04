import asyncio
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

    async def reload_plan(self, *, sources=None, days="3", history=True, reprocess=False):
        data = {"source": sources or ["-1000000000123"], "days": days}
        if history:
            data["reload_history"] = "1"
        if reprocess:
            data["reprocess"] = "1"
        return await self.send("/scan/reload/preview", data=data)

    async def run_reload(self, plan):
        return await self.send("/scan/reload", data={"confirmed": "1", "plan": plan["plan"]})

    async def test_reload_can_reprocess_ignored_and_errors_without_touching_history(self):
        await self.scan([self.post(i) for i in range(1, 6)])
        self.db.run("UPDATE items SET state='ignored' WHERE msg IN (1, 4, 5)")
        self.db.run("UPDATE items SET state='analysis_error', note='old error' WHERE msg=2")
        self.db.run("UPDATE items SET posted=? WHERE msg=5", (time.time() - 4 * 86400,))
        self.db.run("INSERT INTO jobs(item,kind,target,letter,automatic,random_id,state) VALUES(4,'apply','@hiring_team','sent',0,999,'sent')")
        self.db.run("UPDATE settings SET auto_since=?", (time.time() - 3600,))
        plan = await self.reload_plan(reprocess=True)
        self.assertEqual(plan["count"], 2)
        response = await self.run_reload(plan)
        self.assertIn("повторный разбор: 2", response["message"])
        self.assertEqual([(r["msg"], r["state"], r["auto_eligible"]) for r in self.db.all("SELECT msg,state,auto_eligible FROM items ORDER BY msg")], [(1,"pending",0),(2,"pending",0),(3,"draft",1),(4,"ignored",1),(5,"ignored",1)])
        self.assertEqual(self.db.one("SELECT note FROM items WHERE msg=2")[0], "")
        self.assertEqual(self.db.one("SELECT state FROM jobs WHERE item=4")[0], "sent")
        await self.e.analyze_one()
        await self.e.analyze_one()
        self.assertEqual(self.db.one("SELECT count(*) FROM jobs")[0], 1)
        self.assertEqual(len(self.requests), 7)

    async def test_reload_reprocess_rejects_stale_confirmation(self):
        await self.scan([self.post()])
        self.db.run("UPDATE items SET state='ignored'")
        plan = await self.reload_plan(reprocess=True)
        self.db.run("UPDATE items SET state='analysis_error'")
        response = await self.http.post("/scan/reload", data={"confirmed": "1", "plan": plan["plan"]})
        self.assertEqual(response.status_code, 400)
        self.assertEqual(self.db.one("SELECT state FROM items")[0], "analysis_error")
        self.assertEqual(self.db.one("SELECT reload_pending FROM sources")[0], 0)

    async def test_forced_reload_preserves_cards_and_never_auto_sends_restored_posts(self):
        await self.scan([self.post(5)])
        await self.send("/items/1/edit", data={"target": "@hiring_team", "letter": "Мой сохранённый черновик"})
        await self.send("/mode/auto", data={"enabled": "1"})
        denied = await self.http.post("/scan/reload", data={})
        self.assertEqual(denied.status_code, 400)
        await self.run_reload(await self.reload_plan())
        self.assertEqual(self.db.one("SELECT reload_pending FROM sources")[0], 1)
        self.assertEqual(self.db.one("SELECT cursor FROM sources")[0], 0)
        self.tg.feed = [self.post(4), self.post(5)]
        await self.e.scan_if_due()
        self.assertEqual(self.db.one("SELECT reload_pending FROM sources")[0], 0)
        self.assertEqual(self.db.one("SELECT count(*) FROM items")[0], 2)
        self.assertEqual(self.db.one("SELECT letter FROM items WHERE msg=5")[0], "Мой сохранённый черновик")
        self.assertEqual(self.db.one("SELECT auto_eligible FROM items WHERE msg=4")[0], 0)
        await self.e.analyze_one()
        self.assertEqual(self.db.one("SELECT state FROM items WHERE msg=4")[0], "draft")
        self.assertEqual(self.db.one("SELECT count(*) FROM jobs")[0], 0)

    async def test_forced_reload_requires_idle_unpaused_and_preserves_pending_on_interrupt(self):
        await self.send("/maintenance/pause", data={"paused": "1"})
        self.assertEqual((await self.http.post("/scan/reload/preview", data={"source": "-1000000000123", "days": "3", "reload_history": "1"})).status_code, 400)
        await self.send("/maintenance/pause", data={"paused": "0"})
        self.e.scanning = True
        self.assertEqual((await self.http.post("/scan/reload/preview", data={"source": "-1000000000123", "days": "3", "reload_history": "1"})).status_code, 400)
        self.e.scanning = False
        await self.run_reload(await self.reload_plan())
        entered, release = asyncio.Event(), asyncio.Event()
        async def delayed_posts(source):
            entered.set()
            await release.wait()
            yield self.post()
        self.tg.posts = delayed_posts
        task = asyncio.create_task(self.e.scan_if_due())
        await entered.wait()
        await self.send("/maintenance/pause", data={"paused": "1"})
        release.set()
        await task
        self.assertEqual(self.db.one("SELECT reload_pending FROM sources")[0], 1)
        self.assertEqual(self.db.one("SELECT cursor FROM sources")[0], 0)

    async def test_reload_scope_range_modes_and_one_use_confirmation(self):
        await self.scan([self.post(1), self.post(2)])
        source = self.db.one("SELECT id FROM sources")[0]
        self.db.run("INSERT INTO sources(id,title,username,start_at,cursor) VALUES(-888,'Другой','other',1,77)")
        self.db.run("UPDATE items SET state='skipped' WHERE msg=1")
        self.db.run("UPDATE items SET state='ignored', posted=? WHERE msg=2", (time.time()-10*86400,))
        self.db.run("INSERT INTO items(source,msg,posted,url,post,resume,state) VALUES(-888,44,?,'https://example.test','post',?,'ignored')", (time.time(), self.db.settings()["resume"]))
        plan = await self.reload_plan(sources=[str(source)], days="30", history=False, reprocess=True)
        self.assertEqual(plan["count"], 2)
        await self.run_reload(plan)
        self.assertEqual(self.db.one("SELECT cursor FROM sources WHERE id=-888")[0], 77)
        self.assertEqual(self.db.one("SELECT state FROM items WHERE source=-888")[0], 'ignored')
        self.assertEqual(self.db.one("SELECT count(*) FROM items WHERE source=? AND state='pending' AND auto_eligible=0", (source,))[0], 2)
        again = await self.http.post("/scan/reload", data={"confirmed":"1", "plan":plan["plan"]})
        self.assertEqual(again.status_code, 400)
        self.assertFalse(self.e.requested)

    async def test_reload_selected_source_does_not_scan_other_chats(self):
        source = self.db.one("SELECT id FROM sources")[0]
        self.db.run("UPDATE sources SET cursor=77 WHERE id=?", (source,))
        self.db.run("INSERT INTO sources(id,title,username,start_at,cursor) VALUES(-888,'Другой','other',1,88)")
        seen = []
        async def capture(source):
            seen.append(source["id"])
            if False: yield None
        self.tg.posts = capture
        plan = await self.reload_plan(sources=[str(source)], days="0")
        await self.run_reload(plan)
        await self.e.scan_if_due()
        self.assertEqual(seen, [source])
        self.assertEqual(self.db.one("SELECT cursor FROM sources WHERE id=-888")[0], 88)

    async def test_pause_during_scan_does_not_advance_cursor(self):
        entered, release = asyncio.Event(), asyncio.Event()
        async def delayed_posts(source):
            entered.set()
            await release.wait()
            yield self.post()
        self.tg.posts = delayed_posts
        await self.send("/scan")
        task = asyncio.create_task(self.e.scan_if_due())
        await entered.wait()
        await self.send("/maintenance/pause", data={"paused": "1"})
        await self.send("/maintenance/pause", data={"paused": "0"})
        release.set()
        await task
        self.assertEqual(self.db.one("SELECT cursor FROM sources")[0], 0)
        self.assertEqual(self.db.one("SELECT count(*) FROM items")[0], 0)

    async def test_paused_state_persists_in_database(self):
        await self.send("/maintenance/pause", data={"paused": "1"})
        from app.store import Store
        other = Store(self.folder)
        try:
            self.assertEqual(other.settings()["processing_paused"], 1)
        finally:
            other.conn.close()

    async def test_pause_during_prepare_never_delivers_even_after_resume(self):
        await self.scan([self.post()])
        await self.send("/queue/apply", data={"item": "1"})
        entered, release = asyncio.Event(), asyncio.Event()
        original = self.tg.prepare
        async def slow_prepare(*args):
            entered.set()
            await release.wait()
            return await original(*args)
        self.tg.prepare = slow_prepare
        task = asyncio.create_task(self.e.send_one())
        await entered.wait()
        await self.send("/maintenance/pause", data={"paused": "1"})
        await self.send("/maintenance/pause", data={"paused": "0"})
        release.set()
        self.assertFalse(await task)
        self.assertEqual(self.tg.sent, [])
        self.assertEqual(self.db.one("SELECT state FROM jobs")[0], "queued")

    async def test_cleanup_during_prepare_cannot_send_removed_job(self):
        await self.scan([self.post()])
        await self.send("/queue/apply", data={"item": "1"})
        entered, release = asyncio.Event(), asyncio.Event()
        original = self.tg.prepare
        async def slow_prepare(*args):
            entered.set()
            await release.wait()
            return await original(*args)
        self.tg.prepare = slow_prepare
        task = asyncio.create_task(self.e.send_one())
        await entered.wait()
        await self.send("/maintenance/pause", data={"paused": "1"})
        await self.send("/maintenance/clear-queue", data={"confirmed": "1", "revision": str(self.db.conn.total_changes)})
        await self.send("/maintenance/pause", data={"paused": "0"})
        release.set()
        self.assertFalse(await task)
        self.assertEqual(self.tg.sent, [])
        self.assertEqual(self.db.one("SELECT count(*) FROM jobs")[0], 0)
        self.assertEqual(self.db.one("SELECT state FROM items")[0], "draft")

    async def test_pause_during_delivery_keeps_honest_sending_state(self):
        await self.scan([self.post()])
        await self.send("/queue/apply", data={"item": "1"})
        entered, release = asyncio.Event(), asyncio.Event()
        original = self.tg.deliver
        async def slow_deliver(*args):
            entered.set()
            await release.wait()
            await original(*args)
        self.tg.deliver = slow_deliver
        task = asyncio.create_task(self.e.send_one())
        await entered.wait()
        await self.send("/maintenance/pause", data={"paused": "1"})
        self.assertEqual(self.db.one("SELECT state FROM jobs")[0], "sending")
        self.assertIn("отправляются: 1", (await self.http.get("/")).text)
        release.set()
        await task
        self.assertEqual(self.db.one("SELECT state FROM jobs")[0], "sent")
        self.assertFalse(await self.e.send_one())

    async def test_pause_discards_inflight_analysis_even_if_resumed(self):
        self.tg.feed = [self.post()]
        await self.send("/scan")
        await self.e.scan_if_due()
        entered, release = asyncio.Event(), asyncio.Event()
        async def slow_analyze(*args):
            entered.set()
            await release.wait()
            return vacancy()
        self.e.ai.analyze = slow_analyze
        task = asyncio.create_task(self.e.analyze_one())
        await entered.wait()
        await self.send("/maintenance/pause", data={"paused": "1"})
        await self.send("/maintenance/pause", data={"paused": "0"})
        release.set()
        self.assertFalse(await task)
        self.assertEqual(self.db.one("SELECT state FROM items")[0], "pending")

    async def test_cleanup_requires_pause_confirmation_and_unchanged_revision(self):
        await self.scan([self.post(1), self.post(2), self.post(3)])
        await self.send("/queue/apply", data={"item": "1"})
        await self.e.send_one()
        await self.send("/queue/apply", data={"item": "2"})
        revision = self.db.conn.total_changes
        data = {"revision": str(revision), "confirmed": "1"}
        self.assertEqual((await self.http.post("/maintenance/clear-queue", data=data)).status_code, 400)
        await self.send("/maintenance/pause", data={"paused": "1"})
        stale = await self.http.post("/maintenance/clear-queue", data=data)
        self.assertEqual(stale.status_code, 400)
        revision = self.db.conn.total_changes
        denied = await self.http.post("/maintenance/clear-queue", data={"revision": str(revision)})
        self.assertEqual(denied.status_code, 400)
        await self.send("/maintenance/clear-queue", data={"revision": str(revision), "confirmed": "1"})
        self.assertEqual([r[0] for r in self.db.all("SELECT state FROM jobs")], ["sent"])
        revision = self.db.conn.total_changes
        await self.send("/maintenance/delete-items", data={"revision": str(revision), "confirmed": "1"})
        self.assertEqual([r[0] for r in self.db.all("SELECT id FROM items")], [1])
        self.assertEqual(self.db.one("SELECT state FROM jobs")[0], "sent")
        self.assertEqual(self.db.one("SELECT cursor FROM sources")[0], 3)
        self.assertIsNotNone(self.db.settings()["resume"])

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
