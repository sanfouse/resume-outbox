import asyncio
import hashlib
import os
import secrets
import time
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import urlencode, urlsplit

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.middleware.trustedhost import TrustedHostMiddleware
from telethon import errors

from .content import DeepSeek, resume_text
from .engine import Engine
from .store import GROUPS, STATUS_LABELS, Store, tab_totals
from .telegram import Telegram, describe

BASE = Path(__file__).parent
templates = Jinja2Templates(directory=BASE / "templates")


def reload_candidates(db, cutoff, source_ids):
    marks = ",".join("?" for _ in source_ids)
    rows = db.all(f"""SELECT i.id, i.state FROM items i
        WHERE i.source IN ({marks}) AND i.posted>=?
        AND i.state IN ('ignored','analysis_error','skipped')
        AND NOT EXISTS (SELECT 1 FROM jobs j WHERE j.item=i.id) ORDER BY i.id""",
        (*source_ids, cutoff))
    payload = ";".join(f"{row['id']}:{row['state']};" for row in rows).encode("ascii")
    return len(rows), hashlib.sha256(payload).hexdigest()


def make_app(directory=None, adapters=None):
    @asynccontextmanager
    async def lifespan(app):
        os.umask(0o077)
        path = Path(directory or os.getenv("DATA_DIR", "data"))
        db = Store(path)
        stored = db.one(
            "SELECT api_id,api_hash,deepseek_key FROM connections WHERE id=1"
        )
        tg_params = (
            (stored["api_id"], stored["api_hash"])
            if stored["api_id"]
            else (os.getenv("TG_API_ID", ""), os.getenv("TG_API_HASH", ""))
        )
        config = db.one("SELECT * FROM ai_config WHERE id=1")
        tg, ai = adapters or (
            Telegram(path, *tg_params),
            DeepSeek(
                config["api_key"] if config else (stored["deepseek_key"] or os.getenv("DEEPSEEK_API_KEY", "")),
                config["model"] if config else (os.getenv("DEEPSEEK_MODEL") or "deepseek-flash"),
                url=config["url"] if config else "https://api.deepseek.com/chat/completions",
                auth=config["auth"] if config else "bearer", legacy=not bool(config),
            ),
        )
        app.state.engine = Engine(db, tg, ai)
        app.state.token = secrets.token_urlsafe(32)
        app.state.reload_plans = {}
        app.state.engine.start()
        try:
            yield
        finally:
            await app.state.engine.close()

    web = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    web.add_middleware(
        TrustedHostMiddleware, allowed_hosts=["localhost", "127.0.0.1", "[::1]"]
    )
    web.mount("/static", StaticFiles(directory=BASE / "static"), name="static")

    @web.middleware("http")
    async def local_only(request, call_next):
        if request.method == "POST" and not secrets.compare_digest(
            web.state.token, request.headers.get("x-local-token", "")
        ):
            return JSONResponse(
                {"error": "Обновите страницу и повторите действие."}, status_code=403
            )
        response = await call_next(request)
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; img-src 'self' data:; "
            "script-src 'self'; style-src 'self'; frame-ancestors 'none'; form-action 'self'; base-uri 'none'"
        )
        return response

    @web.exception_handler(ValueError)
    async def bad_input(request, exc):
        return JSONResponse({"error": str(exc)}, status_code=400)

    @web.exception_handler(errors.RPCError)
    async def bad_tg(request, exc):
        if isinstance(exc, errors.FloodWaitError):
            web.state.engine.db.pause(exc.seconds)
        return JSONResponse({"error": describe(exc)}, status_code=400)

    def engine():
        return web.state.engine

    def login_revision():
        tg = engine().tg
        return f"{tg.state}-{tg.qr_number}"

    def signals():
        e = engine()
        return (
            web.state.token[:8],
            e.db.conn.total_changes,
            e.scanning,
            e.requested,
            e.activity,
            login_revision(),
            e.tg.user,
            e.tg.error,
            e.error,
            e.db.settings()["flood_until"] > time.time(),
        )

    def context(request):
        e = engine()
        s = e.db.settings()
        return {
            "request": request,
            "reload_plan": True,
            "settings": s,
            "tg": e.tg,
            "login_revision": login_revision(),
            "reload_pending": e.db.one("SELECT count(*) FROM sources WHERE active=1 AND reload_pending=1")[0],
            "maintenance": {
                "queued": e.db.one("SELECT count(*) FROM jobs WHERE state='queued'")[0],
                "sending": e.db.one("SELECT count(*) FROM jobs WHERE state='sending'")[0],
                "removable": e.db.one("SELECT count(*) FROM items i WHERE NOT EXISTS (SELECT 1 FROM jobs j WHERE j.item=i.id)")[0],
                "protected": e.db.one("SELECT count(*) FROM items i WHERE EXISTS (SELECT 1 FROM jobs j WHERE j.item=i.id)")[0],
                "revision": e.db.conn.total_changes,
            },
            "ai_key": bool(e.ai.key),
            "ai_url": getattr(e.ai, "url", "https://api.deepseek.com/chat/completions"),
            "ai_model": getattr(e.ai, "model", "deepseek-flash"),
            "ai_auth": getattr(e.ai, "auth", "bearer"),
            "token": web.state.token,
            "sources": e.db.all(
                "SELECT * FROM sources WHERE active=1 ORDER BY title COLLATE NOCASE"
            ),
            "resume": e.db.one(
                "SELECT id,filename FROM resumes WHERE id=?", (s["resume"],)
            ),
            "scanning": e.scanning or e.requested,
            "activity": e.activity,
            "error": e.error,
            "flood": s["flood_until"] if s["flood_until"] > time.time() else 0,
        }

    @web.get("/health")
    async def health():
        return {"ok": engine().db.one("SELECT 1")[0] == 1}

    @web.get("/signals")
    async def check_signals():
        return {"revision": signals(), "auth": login_revision()}

    @web.get("/")
    async def home(request: Request, tab: str = "queue", page: int = 1):
        tab = tab if tab in GROUPS else "queue"
        db = engine().db
        requested = set(request.query_params.getlist("status"))
        selected = [s for s in GROUPS[tab] if s in requested]
        status_counts = db.status_counts()
        total = sum(status_counts.get(s, 0) for s in selected or GROUPS[tab])
        pages = max(1, (total + 29) // 30)
        page = max(1, min(page, pages))
        ctx = context(request) | {
            "tab": tab,
            "counts": tab_totals(status_counts),
            "labels": STATUS_LABELS,
            "status_options": GROUPS[tab],
            "status_counts": status_counts,
            "selected": selected,
            "page_query": urlencode({"tab": tab, "status": selected}, doseq=True),
            "cards": db.cards(tab, (page - 1) * 30, statuses=selected),
            "page": page,
            "pages": pages,
            "revision": signals(),
            "ready": not engine().readiness(),
        }
        return templates.TemplateResponse(request, "index.html", ctx)

    @web.get("/panel/{name}")
    async def panel(request: Request, name: str, item: int = 0):
        e = engine()
        ctx = context(request)
        if name == "resume":
            s = ctx["settings"]
            ctx["file"] = e.db.one(
                "SELECT id,filename,text FROM resumes WHERE id=?",
                (s["preview"] or s["resume"],),
            )
        elif name == "edit":
            ctx["card"] = e.db.one(
                "SELECT i.*,r.filename FROM items i JOIN resumes r ON i.resume=r.id WHERE i.id=?",
                (item,),
            )
            if not ctx["card"]:
                raise ValueError("Карточка не найдена.")
        elif name == "sources":
            ctx["go_chats"] = (
                (BASE / "static" / "go-chats.txt")
                .read_text(encoding="utf-8")
                .splitlines()
            )
        elif name not in {"account", "filters"}:
            raise ValueError("Раздел не найден.")
        return templates.TemplateResponse(request, "panel.html", ctx | {"panel": name})

    @web.post("/account/qr")
    async def qr(request: Request):
        f = await request.form()
        credentials = None
        if "api_id" in f or "api_hash" in f:
            credentials = (
                str(f.get("api_id", "")).strip(),
                str(f.get("api_hash", "")).strip(),
            )
        e = engine()
        await e.tg.start_qr(credentials)
        if credentials:
            e.db.run(
                "UPDATE connections SET api_id=?,api_hash=? WHERE id=1", credentials
            )
        return {"account_part": "telegram-login"}

    @web.post("/account/password")
    async def password(request: Request):
        f = await request.form()
        await engine().tg.password(f["password"])
        return {"account_part": "telegram-login", "message": "Telegram подключён."}

    @web.post("/account/deepseek")
    async def deepseek_key(request: Request):
        key = str((await request.form()).get("key", "")).strip()
        if (
            not key
            or len(key) > 512
            or not key.isascii()
            or not all(33 <= ord(c) <= 126 for c in key)
        ):
            raise ValueError("Вставьте ключ DeepSeek одним значением без пробелов.")
        e = engine()
        e.db.run("UPDATE connections SET deepseek_key=? WHERE id=1", (key,))
        e.db.run("DELETE FROM ai_config WHERE id=1")
        e.ai.key = key
        e.ai.url = "https://api.deepseek.com/chat/completions"
        e.ai.model = os.getenv("DEEPSEEK_MODEL") or "deepseek-flash"
        e.ai.auth, e.ai.legacy = "bearer", True
        return {
            "account_part": "deepseek-settings",
            "message": "Ключ DeepSeek сохранён.",
        }

    @web.post("/account/ai")
    async def ai_settings(request: Request):
        f = await request.form()
        url = str(f.get("url", "")).strip()
        model = str(f.get("model", "")).strip()
        auth = str(f.get("auth", ""))
        key = str(f.get("key", "")).strip()
        try:
            parts = urlsplit(url)
            valid_url = (parts.scheme in {"http", "https"} and parts.hostname
                         and parts.port != 0 and not parts.username and not parts.password
                         and not parts.query and not parts.fragment and len(url) <= 2048
                         and all(33 <= ord(c) <= 126 for c in url))
        except ValueError:
            valid_url = False
        if not valid_url:
            raise ValueError("Укажите полный HTTP(S) URL без логина, пароля, параметров и фрагмента.")
        if not model or len(model) > 256 or any(ord(c) < 32 for c in model):
            raise ValueError("Укажите название модели до 256 знаков.")
        if auth not in {"bearer", "none"}:
            raise ValueError("Выберите способ авторизации.")
        if key and (len(key) > 512 or not key.isascii() or not all(33 <= ord(c) <= 126 for c in key)):
            raise ValueError("Ключ должен быть одним значением без пробелов.")
        e = engine()
        old = e.db.one("SELECT * FROM ai_config WHERE id=1")
        if auth == "bearer" and not key:
            if old and old["url"] == url and old["auth"] == "bearer":
                key = old["api_key"]
            elif not old and getattr(e.ai, "url", "") == url and getattr(e.ai, "auth", "bearer") == "bearer":
                key = e.ai.key
            if not key:
                raise ValueError("Введите ключ для этого адреса API.")
        if auth == "none":
            key = ""
        e.db.run("INSERT OR REPLACE INTO ai_config(id,url,model,auth,api_key) VALUES(1,?,?,?,?)", (url, model, auth, key))
        e.ai.url, e.ai.model, e.ai.auth, e.ai.key, e.ai.legacy = url, model, auth, key, False
        return {"account_part": "deepseek-settings", "message": "Настройки API сохранены."}

    @web.post("/dialogs")
    async def dialogs():
        if not engine().tg.user:
            raise ValueError("Сначала подключите Telegram.")
        return {"dialogs": await engine().tg.dialogs()}

    @web.post("/sources")
    async def add_sources(request: Request):
        e = engine()
        if not e.tg.user:
            raise ValueError("Подключите Telegram на вкладке «Аккаунт».")
        f = await request.form()
        refs = list(
            dict.fromkeys(
                x.strip()
                for x in [*str(f.get("refs", "")).splitlines(), *f.getlist("dialog")]
                if x.strip()
            )
        )
        if not refs:
            raise ValueError("Вставьте адрес чата или выберите диалог.")
        added, issues = [], []
        for ref in refs:
            try:
                entity = await e.tg.source(ref)
                e.db.run(
                    """INSERT INTO sources(id,title,username,start_at) VALUES(?,?,?,0)
                         ON CONFLICT(id) DO UPDATE SET active=1,title=excluded.title,username=excluded.username""",
                    entity,
                )
                added.append(entity[1])
            except errors.FloodWaitError:
                raise
            except (errors.RPCError, OSError, ValueError, RuntimeError) as exc:
                issues.append(f"{ref} — {describe(exc)}")
        return {
            "panel": "sources",
            "message": f"Добавлено чатов: {len(added)}."
            + (" " + " ".join(issues) if issues else ""),
        }

    @web.post("/sources/{source}/remove")
    async def remove_source(source: int):
        db = engine().db
        with db.conn as conn:
            conn.execute("UPDATE sources SET active=0 WHERE id=?", (source,))
            conn.execute(
                """DELETE FROM jobs WHERE state='queued' AND automatic=1 AND item IN
                            (SELECT id FROM items WHERE source=?)""",
                (source,),
            )
        return {"panel": "sources"}

    @web.post("/resume/upload")
    async def upload(request: Request):
        async with request.form(max_files=1) as f:
            file = f.get("file")
            if not file or not getattr(file, "filename", None):
                raise ValueError("Выберите файл резюме.")
            data = await file.read(10 * 1024 * 1024 + 1)
            filename = Path(file.filename.replace("\\", "/")).name
        if not data or len(data) > 10 * 1024 * 1024:
            raise ValueError("Размер файла должен быть от 1 байта до 10 МБ.")
        text = await asyncio.to_thread(resume_text, filename, data)
        db = engine().db
        with db.conn as conn:
            file_id = conn.execute(
                "INSERT INTO resumes(filename,original,text) VALUES(?,?,?)",
                (filename, data, text),
            ).lastrowid
            conn.execute("UPDATE settings SET preview=?", (file_id,))
            prune_resumes(conn)
        return {"panel": "resume", "message": "Проверьте текст и сохраните резюме."}

    @web.post("/resume/confirm")
    async def confirm(request: Request):
        f = await request.form()
        text = str(f.get("text", "")).strip()
        if not 1 <= len(text) <= 80000:
            raise ValueError(
                "Введите проверенный текст резюме длиной до 80 000 знаков."
            )
        fid, db = int(f["id"]), engine().db
        with db.conn as conn:
            s = db.settings()
            if fid != (s["preview"] or s["resume"]):
                raise ValueError("Резюме изменилось. Откройте раздел заново.")
            if fid == s["resume"]:
                fid = conn.execute(
                    """INSERT INTO resumes(filename, original, text)
                                SELECT filename,original,? FROM resumes WHERE id=?""",
                    (text, fid),
                ).lastrowid
            else:
                conn.execute("UPDATE resumes SET text=? WHERE id=?", (text, fid))
            conn.execute("UPDATE settings SET resume=?,preview=NULL", (fid,))
            prune_resumes(conn)
        return {"close": True, "message": "Резюме сохранено."}

    @web.post("/filters")
    async def filters(request: Request):
        f = await request.form()
        engine().db.run(
            "UPDATE settings SET required=?,excluded=?",
            (str(f.get("required", "")).strip(), str(f.get("excluded", "")).strip()),
        )
        return {"close": True, "message": "Фильтры сохранены."}

    @web.post("/mode/{name}")
    async def mode(name: str, request: Request):
        e = engine()
        on = (await request.form()).get("enabled") == "1"
        if on and e.readiness():
            raise ValueError(e.readiness())
        if name == "background":
            e.db.run("UPDATE settings SET background=?", (on,))
        elif name == "auto":
            with e.db.conn as conn:
                if on:
                    conn.execute(
                        "UPDATE settings SET auto_since=? WHERE auto_since=0",
                        (time.time(),),
                    )
                else:
                    conn.execute("UPDATE settings SET auto_since=0")
                    conn.execute(
                        "DELETE FROM jobs WHERE state='queued' AND automatic=1"
                    )
        else:
            raise ValueError("Режим не найден.")
        return {"message": "Режим поиска обновлён."}

    @web.post("/scan")
    async def scan():
        e = engine()
        if e.db.settings()["processing_paused"]:
            raise ValueError("Сначала возобновите обработку.")
        if problem := e.readiness():
            raise ValueError(problem)
        if not e.scanning:
            e.requested = True
        return {"message": "Проверка поставлена в очередь."}

    @web.post("/scan/reload/preview")
    async def preview_reload(request: Request):
        form = await request.form()
        e = engine()
        if e.db.settings()["processing_paused"]:
            raise ValueError("Сначала возобновите обработку.")
        if problem := e.readiness():
            raise ValueError(problem)
        if e.scanning or e.requested:
            raise ValueError("Дождитесь завершения текущей проверки.")
        try:
            ids = sorted(set(int(value) for value in form.getlist("source")))
            days = int(form.get("days", "3"))
        except (TypeError, ValueError):
            raise ValueError("Проверьте выбранные чаты и период.") from None
        if not ids or len(ids) > 500 or days not in {0, 1, 3, 7, 30, 90}:
            raise ValueError("Выберите от 1 до 500 чатов и допустимый период.")
        marks = ",".join("?" for _ in ids)
        active = e.db.all(f"SELECT id FROM sources WHERE active=1 AND id IN ({marks}) ORDER BY id", ids)
        if [row["id"] for row in active] != ids:
            raise ValueError("Список чатов изменился. Обновите страницу.")
        reload_history = form.get("reload_history") == "1"
        reprocess = form.get("reprocess") == "1"
        if not reload_history and not reprocess:
            raise ValueError("Выберите загрузку истории или повторный разбор.")
        cutoff = int(time.time()) - days * 86400 if days else 1
        count, fingerprint = reload_candidates(e.db, cutoff, ids) if reprocess else (0, "")
        plans = web.state.reload_plans
        now = time.time()
        for key, value in list(plans.items()):
            if now - value["created"] > 300:
                del plans[key]
        if len(plans) >= 100:
            raise ValueError("Слишком много ожидающих подтверждений. Повторите позже.")
        plan_id = secrets.token_urlsafe(24)
        plans[plan_id] = {"created": now, "ids": ids, "days": days, "cutoff": cutoff,
                          "reload_history": reload_history, "reprocess": reprocess,
                          "count": count, "fingerprint": fingerprint}
        return {"plan": plan_id, "chats": len(ids), "days": days, "count": count,
                "reload_history": reload_history, "reprocess": reprocess}

    @web.post("/scan/reload")
    async def reload_vacancies(request: Request):
        form = await request.form()
        if form.get("confirmed") != "1":
            raise ValueError("Подтвердите повторную загрузку.")
        plan = web.state.reload_plans.pop(str(form.get("plan", "")), None)
        if not plan or time.time() - plan["created"] > 300:
            raise ValueError("Подтверждение устарело. Повторите выбор.")
        e = engine()
        if e.db.settings()["processing_paused"]:
            raise ValueError("Сначала возобновите обработку.")
        if problem := e.readiness():
            raise ValueError(problem)
        if e.scanning or e.requested:
            raise ValueError("Дождитесь завершения текущей проверки.")
        ids, cutoff = plan["ids"], plan["cutoff"]
        marks = ",".join("?" for _ in ids)
        active = e.db.all(f"SELECT id FROM sources WHERE active=1 AND id IN ({marks}) ORDER BY id", ids)
        if [row["id"] for row in active] != ids:
            raise ValueError("Список чатов изменился. Повторите выбор.")
        if plan["reprocess"]:
            count, fingerprint = reload_candidates(e.db, cutoff, ids)
            if count != plan["count"] or fingerprint != plan["fingerprint"]:
                raise ValueError("Список для повторного разбора изменился. Повторите выбор.")
        with e.db.conn as conn:
            count = 0
            if plan["reprocess"]:
                count = conn.execute(f"""UPDATE items SET state='pending', note='', auto_eligible=0
                    WHERE source IN ({marks}) AND posted>=? AND state IN ('ignored','analysis_error','skipped')
                    AND NOT EXISTS (SELECT 1 FROM jobs WHERE jobs.item=items.id)""", (*ids, cutoff)).rowcount
            if plan["reload_history"]:
                conn.execute(f"UPDATE sources SET cursor=0,start_at=?,reload_pending=1 WHERE active=1 AND id IN ({marks})", (cutoff, *ids))
        if plan["reload_history"]:
            e.requested_sources = set(ids)
            e.requested = True
        return {"message": f"Готово: выбранных чатов {len(ids)}, записей поставлено на повторный разбор: {count}."}

    @web.post("/maintenance/pause")
    async def pause_processing(request: Request):
        e = engine()
        paused = (await request.form()).get("paused") == "1"
        e.set_paused(paused)
        return {"message": "Обработка приостановлена." if paused else "Обработка возобновлена."}

    @web.post("/maintenance/{action}")
    async def maintenance(action: str, request: Request):
        if action not in {"clear-queue", "delete-items"}:
            raise ValueError("Неизвестное действие.")
        f = await request.form()
        e = engine()
        if not e.db.settings()["processing_paused"]:
            raise ValueError("Перед очисткой приостановите обработку.")
        if str(f.get("revision", "")) != str(e.db.conn.total_changes):
            raise ValueError("Данные изменились. Обновите страницу и подтвердите действие снова.")
        if f.get("confirmed") != "1":
            raise ValueError("Подтвердите очистку.")
        if action == "clear-queue":
            changed = e.db.run("DELETE FROM jobs WHERE state='queued'").rowcount
            return {"message": f"Удалено заданий из очереди: {changed}."}
        changed = e.db.run("DELETE FROM items WHERE NOT EXISTS (SELECT 1 FROM jobs WHERE jobs.item=items.id)").rowcount
        return {"message": f"Удалено вакансий без истории отправки: {changed}."}

    @web.post("/queue/{kind}")
    async def queue(kind: str, request: Request):
        if kind not in {"test", "apply"}:
            raise ValueError("Неизвестная операция.")
        ids = [int(x) for x in (await request.form()).getlist("item")]
        engine().queue(ids, kind)
        return {"message": "Добавлено в очередь отправки."}

    @web.post("/items/{item}/{action}")
    async def update(item: int, action: str, request: Request):
        e = engine()
        f = await request.form()
        if action == "edit":
            e.edit(item, str(f.get("target", "")), str(f.get("letter", "")))
        elif action == "find-contact":
            return {"message": await e.find_contact(item)}
        elif action == "skip":
            e.skip(item)
        elif action == "retry":
            e.db.run(
                "UPDATE items SET state='pending',note='' WHERE id=? AND state='analysis_error'",
                (item,),
            )
        elif action in {"confirm", "dismiss"}:
            e.db.run(
                "UPDATE jobs SET state=?,detail=? WHERE item=? AND kind='apply' AND state='unknown'",
                (
                    "sent" if action == "confirm" else "skipped",
                    "Проверено вручную.",
                    item,
                ),
            )
        else:
            raise ValueError("Неизвестное действие.")
        return {"close": True, "message": "Карточка обновлена."}

    return web


def prune_resumes(conn):
    conn.execute("""DELETE FROM resumes WHERE id NOT IN (SELECT resume FROM items)
        AND id!=coalesce((SELECT resume FROM settings),0) AND id!=coalesce((SELECT preview FROM settings),0)""")


app = make_app()
