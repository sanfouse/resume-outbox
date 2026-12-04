import asyncio
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
from telethon import errors, types

from app.web import make_app


class AccountSetupTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name)
        env = patch.dict(
            os.environ, {"TG_API_ID": "", "TG_API_HASH": "", "DEEPSEEK_API_KEY": ""}
        )
        env.start()
        self.addCleanup(env.stop)
        self.client = AsyncMock()
        self.client.is_connected = lambda: True
        self.client.get_me.return_value = None
        self.client.qr_login.return_value = SimpleNamespace(
            url="tg://login?token=test", wait=asyncio.Event().wait
        )
        factory = patch("app.telegram.TelegramClient", return_value=self.client)
        self.factory = factory.start()
        self.addCleanup(factory.stop)
        self.params = {"api_id": "12345", "api_hash": "0123456789abcdef" * 2}
        await self.start()

    async def start(self):
        self.app = make_app(self.path)
        self.life = self.app.router.lifespan_context(self.app)
        await self.life.__aenter__()
        self.http = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.app),
            base_url="http://localhost",
            headers={"x-local-token": self.app.state.token},
        )

    async def stop(self):
        await self.http.aclose()
        await self.life.__aexit__(None, None, None)

    async def asyncTearDown(self):
        await self.stop()

    async def panel(self):
        return (await self.http.get("/panel/account")).text

    async def test_settings_immediately_apply_and_restore_after_restart(self):
        html = await self.panel()
        self.assertIn('name="api_id"', html)
        self.assertNotIn(".env", html)
        saved = await self.http.post("/account/qr", data=self.params)
        self.assertEqual(saved.status_code, 200, saved.text)
        self.assertIn("data:image/svg+xml;base64,", await self.panel())
        key = "test-deepseek-key"
        self.assertEqual(
            (await self.http.post("/account/deepseek", data={"key": key})).status_code,
            200,
        )
        self.assertEqual(self.app.state.engine.ai.key, key)
        # Reopening the dialog in another tab shares the same pending QR.
        await self.http.post("/account/qr")
        self.client.qr_login.assert_awaited_once()
        await self.stop()
        self.client.get_me.return_value = types.User(id=42, first_name="Кандидат")
        await self.start()
        await self.app.state.engine.tasks[0]
        self.factory.assert_called_with(
            str(self.path / "telegram"),
            12345,
            self.params["api_hash"],
            request_retries=1,
            connection_retries=1,
            flood_sleep_threshold=0,
            raise_last_call_error=True,
        )
        self.assertEqual(self.app.state.engine.ai.key, key)
        self.assertIn("Кандидат", await self.panel())
        for url in ("/", "/panel/account", "/signals"):
            body = (await self.http.get(url)).text
            self.assertNotIn(key, body)
            self.assertNotIn(self.params["api_hash"], body)

    async def test_custom_api_settings_do_not_leak_or_reuse_key_on_address_change(self):
        data = {"url": "https://example.test/v1/chat/completions", "model": "model-a", "auth": "bearer", "key": "secret-custom-key"}
        response = await self.http.post("/account/ai", data=data)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertNotIn(data["key"], await self.panel())
        self.assertEqual(self.app.state.engine.ai.key, data["key"])
        changed = await self.http.post("/account/ai", data=data | {"url": "https://other.test/v1/chat/completions", "key": ""})
        self.assertEqual(changed.status_code, 400)
        self.assertNotIn(data["key"], changed.text)
        bad = await self.http.post("/account/ai", data=data | {"url": "https://user:password@example.test/v1"})
        self.assertEqual(bad.status_code, 400)
        await self.stop()
        await self.start()
        self.assertEqual(self.app.state.engine.ai.url, data["url"])
        self.assertEqual(self.app.state.engine.ai.key, data["key"])
        self.assertNotIn(data["key"], await self.panel())
        response = await self.http.post("/account/ai", data=data | {"auth": "none", "key": ""})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.app.state.engine.ai.key, "")

    async def test_no_auth_api_setup_guides_to_missing_resume_and_source(self):
        engine = self.app.state.engine
        engine.tg.user = "Тест"
        engine.ai.auth, engine.ai.key = "none", ""
        page = (await self.http.get("/")).text
        self.assertIn('data-panel="resume">Продолжить настройку', page)
        with engine.db.conn as conn:
            resume = conn.execute(
                "INSERT INTO resumes(filename, original, text) VALUES(?,?,?)",
                ("test.docx", b"test", "Текст резюме"),
            ).lastrowid
            conn.execute("UPDATE settings SET resume=? WHERE id=1", (resume,))
        page = (await self.http.get("/")).text
        self.assertIn('data-panel="sources">Продолжить настройку', page)

    async def test_invalid_params_can_be_corrected_without_restart(self):
        invalid = await self.http.post(
            "/account/qr", data=self.params | {"api_hash": "x"}
        )
        self.assertEqual(invalid.status_code, 400)
        self.factory.assert_not_called()
        self.client.qr_login.side_effect = errors.ApiIdInvalidError(None)
        wrong = await self.http.post("/account/qr", data=self.params)
        self.assertEqual(wrong.status_code, 400)
        self.assertNotIn(self.params["api_hash"], wrong.text)
        self.assertFalse(
            self.app.state.engine.db.one("SELECT api_hash FROM connections")[0]
        )
        self.client.qr_login.side_effect = None
        corrected = await self.http.post("/account/qr", data=self.params)
        self.assertEqual(corrected.status_code, 200)
        self.assertIn('alt="QR-код', await self.panel())

    async def test_existing_environment_and_auto_qr_renewal(self):
        await self.stop()
        with patch.dict(
            os.environ,
            {
                "TG_API_ID": self.params["api_id"],
                "TG_API_HASH": self.params["api_hash"],
            },
        ):
            await self.start()
        await self.app.state.engine.tasks[0]
        self.assertIn("data-auto-qr", await self.panel())
        self.client.qr_login.return_value.wait = AsyncMock(side_effect=TimeoutError())
        await self.http.post("/account/qr")
        await self.app.state.engine.tg.login_task
        self.assertIn("data-auto-qr", await self.panel())
        self.client.qr_login.return_value.wait = asyncio.Event().wait
        await self.http.post("/account/qr")
        self.assertEqual(self.client.qr_login.await_count, 2)
        self.assertEqual((await self.http.get("/signals")).json()["auth"], "qr-2")
