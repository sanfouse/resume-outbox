import asyncio
import logging
import secrets
import time

import httpx
from telethon import errors

from .content import caption_ok, contact_details, matches
from .telegram import describe, normalize_target

log = logging.getLogger(__name__)


class Engine:
    def __init__(self, db, tg, ai):
        self.db, self.tg, self.ai = db, tg, ai
        self.scanning = False
        self.requested = False
        self.activity = ""
        self.error = ""
        self.tasks = []
        self.pause_epoch = 0
        self.requested_sources = None

    def start(self):
        self.tasks = [asyncio.create_task(self.tg.restore())]
        for operation in (self.scan_if_due, self.analyze_one, self.send_one):
            self.tasks.append(asyncio.create_task(self.loop(operation)))

    async def close(self):
        for task in self.tasks:
            task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)
        await self.tg.close()
        await self.ai.client.aclose()
        self.db.conn.close()

    async def loop(self, operation):
        while True:
            try:
                worked = await operation()
            except Exception as exc:
                log.exception("Ошибка фоновой обработки")
                self.error, worked = describe(exc), False
            await asyncio.sleep(0.1 if worked else 1)

    def readiness(self):
        if not self.tg.user:
            return "Подключите аккаунт Telegram."
        if not self.db.settings()["resume"]:
            return "Загрузите резюме и подтвердите его текст."
        if not self.db.one("SELECT 1 FROM sources WHERE active=1"):
            return "Добавьте хотя бы один чат с вакансиями."
        if getattr(self.ai, "auth", "bearer") == "bearer" and not self.ai.key:
            return "Добавьте ключ API в разделе «Аккаунт»."
        return ""

    async def scan_if_due(self):
        s = self.db.settings()
        due = s["background"] and time.time() - s["last_scan"] >= 300
        if (
            s["processing_paused"]
            or not (self.requested or due)
            or self.readiness()
            or s["flood_until"] > time.time()
        ):
            return False
        epoch = self.pause_epoch
        selected = self.requested_sources if self.requested else None
        self.requested_sources = None
        self.scanning, self.requested, self.error = True, False, ""
        try:
            for source in self.db.all(
                "SELECT * FROM sources WHERE active=1 ORDER BY id"
            ):
                if self.interrupted(epoch):
                    break
                if selected is not None and source["id"] not in selected:
                    continue
                self.activity = source["title"]
                if not source["start_at"]:
                    self.db.run(
                        "UPDATE sources SET start_at=? WHERE id=?",
                        (time.time() - 3 * 86400, source["id"]),
                    )
                    source = self.db.one(
                        "SELECT * FROM sources WHERE id=?", (source["id"],)
                    )
                try:
                    completed = True
                    async for post in self.tg.posts(source):
                        if self.interrupted(epoch):
                            completed = False
                            break
                        if not self.db.one(
                            "SELECT active FROM sources WHERE id=?", (source["id"],)
                        )[0]:
                            completed = False
                            break
                        keep = (
                            bool(post.text.strip())
                            and post.date.timestamp() >= source["start_at"]
                        )
                        keep = keep and matches(post.text, s["required"], s["excluded"])
                        self.db.ingest(
                            source["id"], post, self.db.settings()["resume"], keep,
                            auto_eligible=not source["reload_pending"],
                        )
                    if completed:
                        self.db.run(
                            "UPDATE sources SET error='', reload_pending=0 WHERE id=?", (source["id"],)
                        )
                except errors.FloodWaitError as exc:
                    self.db.pause(exc.seconds)
                    if not self.interrupted(epoch):
                        self.requested = True
                    break
                except (errors.RPCError, OSError, ValueError, RuntimeError) as exc:
                    self.db.run(
                        "UPDATE sources SET error=? WHERE id=?",
                        (describe(exc), source["id"]),
                    )
        finally:
            self.scanning, self.activity = False, ""
            if not self.interrupted(epoch):
                self.db.run("UPDATE settings SET last_scan=?", (time.time(),))
        return True

    def interrupted(self, epoch):
        return self.pause_epoch != epoch or bool(self.db.settings()["processing_paused"])

    def set_paused(self, paused):
        if paused:
            self.pause_epoch += 1
            self.requested = False
            self.requested_sources = None
        self.db.run("UPDATE settings SET processing_paused=? WHERE id=1", (int(paused),))

    async def analyze_one(self):
        if self.db.settings()["processing_paused"]:
            return False
        epoch = self.pause_epoch
        row = self.db.one("""SELECT i.*,r.text AS profile FROM items i JOIN resumes r ON r.id=i.resume
                             WHERE i.state='pending' ORDER BY i.id LIMIT 1""")
        if not row:
            return False
        try:
            result = await self.ai.analyze(row["post"], row["profile"])
            if self.interrupted(epoch):
                return False
            if not result.vacancy:
                self.db.run(
                    "UPDATE items SET state='ignored' WHERE id=? AND state='pending'",
                    (row["id"],),
                )
                return True
            target, evidence, note = contact_details(row["post"], row["author"], result)
            with self.db.conn as conn:
                changed = conn.execute(
                    """UPDATE items SET state='draft',title=?,evidence=?,target=?,letter=?,note=?
                    WHERE id=? AND state='pending'""",
                    (
                        result.title,
                        evidence,
                        target,
                        result.letter.strip(),
                        note,
                        row["id"],
                    ),
                ).rowcount
                since = self.db.settings()["auto_since"]
                active = self.db.one(
                    "SELECT active FROM sources WHERE id=?", (row["source"],)
                )[0]
                if changed and target and active and row["auto_eligible"] and since and row["posted"] > since:
                    self.add_job(
                        row["id"], "apply", target, result.letter.strip(), True
                    )
        except (httpx.HTTPError, ValueError) as exc:
            if self.interrupted(epoch):
                return False
            self.db.run(
                "UPDATE items SET state='analysis_error', note=? WHERE id=? AND state='pending'",
                (describe(exc), row["id"]),
            )
        return True

    async def find_contact(self, item):
        if self.db.settings()["processing_paused"]:
            raise ValueError("Сначала возобновите обработку.")
        epoch = self.pause_epoch
        eligible = """i.id=? AND i.state='draft' AND i.target=''
            AND NOT EXISTS (SELECT 1 FROM jobs WHERE item=i.id AND kind='apply' AND state!='failed')"""
        row = self.db.one(
            "SELECT i.post,i.author,r.text FROM items i JOIN resumes r ON r.id=i.resume WHERE "
            + eligible,
            (item,),
        )
        if not row:
            raise ValueError("Поиск доступен для черновика без получателя.")
        try:
            result = await self.ai.analyze(row["post"], row["text"])
        except httpx.RequestError as exc:
            raise ValueError(
                "Не удалось связаться с API модели. Повторите поиск."
            ) from exc
        if self.interrupted(epoch):
            raise ValueError("Обработка приостановлена; результат поиска не сохранён.")
        target, evidence, note = contact_details(row["post"], row["author"], result)
        changed = self.db.run(
            "UPDATE items AS i SET target=?,evidence=?,note=? WHERE " + eligible,
            (target, evidence, note, item),
        )
        if not changed.rowcount:
            raise ValueError("Черновик изменился во время поиска. Обновите очередь.")
        return (
            f"Получатель найден: {target}."
            if target
            else "Однозначный получатель не найден. Проверьте текст вакансии."
        )

    def add_job(self, item, kind, target, letter, automatic=False):
        self.db.conn.execute(
            """INSERT INTO jobs(item,kind,target,letter,automatic,random_id)
            VALUES(?,?,?,?,?,?) ON CONFLICT(item,kind) DO NOTHING""",
            (item, kind, target, letter, automatic, secrets.randbits(63)),
        )

    def queue(self, ids, kind):
        if not self.tg.user:
            raise ValueError("Сначала подключите Telegram.")
        if not ids:
            raise ValueError("Выберите хотя бы один отклик.")
        with self.db.conn as conn:
            for item in dict.fromkeys(ids):
                row = self.db.one("SELECT * FROM items WHERE id=?", (item,))
                if not row or row["state"] != "draft":
                    raise ValueError("Обновите очередь и выберите готовый черновик.")
                old = self.db.one(
                    "SELECT * FROM jobs WHERE item=? AND kind=?", (item, kind)
                )
                if old and old["state"] != "failed":
                    continue
                if not caption_ok(row["letter"]):
                    raise ValueError(
                        "Длина письма должна быть от 1 до 1024 знаков Telegram."
                    )
                target = "me" if kind == "test" else normalize_target(row["target"])
                if old:
                    conn.execute("DELETE FROM jobs WHERE id=?", (old["id"],))
                self.add_job(item, kind, target, row["letter"])

    def edit(self, item, target, letter):
        if not caption_ok(letter):
            raise ValueError("Письмо должно содержать от 1 до 1024 знаков Telegram.")
        target = normalize_target(target) if target.strip() else ""
        with self.db.conn as conn:
            result = conn.execute(
                """UPDATE items SET target=?,letter=? WHERE id=? AND state='draft'
                 AND NOT EXISTS (SELECT 1 FROM jobs WHERE item=? AND kind='apply' AND state!='failed')""",
                (target, letter.strip(), item, item),
            )
            if not result.rowcount:
                raise ValueError(
                    "Этот отклик уже вышел из черновиков. Обновите очередь."
                )
            conn.execute(
                """DELETE FROM jobs WHERE item=? AND (state='failed' OR
                         (kind='test' AND state='sent' AND letter!=?))""",
                (item, letter.strip()),
            )

    def skip(self, item):
        with self.db.conn as conn:
            if self.db.one(
                "SELECT 1 FROM jobs WHERE item=? AND kind='apply' AND state!='failed'",
                (item,),
            ):
                raise ValueError("Отклик уже в очереди отправки.")
            conn.execute(
                "DELETE FROM jobs WHERE item=? AND kind='apply' AND state='failed'",
                (item,),
            )
            conn.execute(
                "UPDATE items SET state='skipped' WHERE id=? AND state IN ('draft','analysis_error','pending')",
                (item,),
            )

    def job_state(self, job, state, detail=""):
        self.db.run("UPDATE jobs SET state=?,detail=? WHERE id=?", (state, detail, job))

    async def send_one(self):
        if not self.tg.user or self.db.settings()["processing_paused"] or self.db.settings()["flood_until"] > time.time():
            return False
        job = self.db.one("""SELECT j.*,i.posted,s.active,r.filename,r.original FROM jobs j JOIN items i ON i.id=j.item JOIN sources s ON s.id=i.source
            JOIN resumes r ON r.id=i.resume WHERE j.state='queued' ORDER BY j.id LIMIT 1""")
        if not job:
            return False
        since = self.db.settings()["auto_since"]
        if job["automatic"] and (
            not since or not job["active"] or job["posted"] <= since
        ):
            self.db.run("DELETE FROM jobs WHERE id=?", (job["id"],))
            return True
        epoch = self.pause_epoch
        try:
            peer, media = await self.tg.prepare(
                job["target"], job["filename"], job["original"]
            )
        except errors.FloodWaitError as exc:
            self.db.pause(exc.seconds)
            return False
        except (errors.RPCError, OSError, ValueError, RuntimeError) as exc:
            if self.interrupted(epoch):
                return False
            self.job_state(job["id"], "failed", describe(exc))
            return True
        # A pause may have happened even if processing has since resumed.
        if self.interrupted(epoch):
            return False
        # Settings can change while resolving the recipient or uploading the file.
        claim = self.db.run(
            "UPDATE jobs SET state='sending',peer=? WHERE id=? AND random_id=? AND state='queued'",
            (peer.id, job["id"], job["random_id"]),
        )
        if not claim.rowcount:
            return True
        try:
            await self.tg.deliver(peer, media, job["letter"], job["random_id"])
        except errors.FloodWaitError as exc:
            with self.db.conn as conn:
                conn.execute("UPDATE jobs SET state='queued' WHERE id=?", (job["id"],))
                conn.execute(
                    "UPDATE settings SET flood_until=max(flood_until,?)",
                    (time.time() + exc.seconds,),
                )
                if job["automatic"] and not self.db.settings()["auto_since"]:
                    conn.execute("DELETE FROM jobs WHERE id=?", (job["id"],))
        except (
            errors.BadRequestError,
            errors.ForbiddenError,
            errors.UnauthorizedError,
        ) as exc:
            state = (
                "unknown"
                if isinstance(exc, errors.RandomIdDuplicateError)
                else "failed"
            )
            self.job_state(job["id"], state, describe(exc))
        except Exception as exc:
            log.exception("Не удалось подтвердить отправку задания %s", job["id"])
            self.job_state(
                job["id"], "unknown", describe(exc) + " Проверьте переписку в Telegram."
            )
        else:
            self.db.run(
                "UPDATE jobs SET state='sent',sent_at=?,detail='' WHERE id=?",
                (time.time(), job["id"]),
            )
        return True
