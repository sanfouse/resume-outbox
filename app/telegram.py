import asyncio
import base64
import io
import mimetypes
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from urllib.parse import urlparse

import qrcode
from qrcode.image.svg import SvgPathImage
from telethon import TelegramClient, errors, functions, types, utils


def describe(exc):
    if type(exc) is ValueError:
        return str(exc)[:300]
    if isinstance(exc, errors.FloodWaitError):
        return f"Telegram попросил подождать {exc.seconds} сек."
    if isinstance(exc, errors.PasswordHashInvalidError):
        return "Неверный пароль двухэтапной проверки."
    if isinstance(exc, errors.ApiIdInvalidError):
        return "Telegram отклонил параметры приложения. Проверьте API ID и API hash на my.telegram.org."
    if isinstance(exc, (errors.UsernameInvalidError, errors.UsernameNotOccupiedError)):
        return "Такой адрес Telegram не найден."
    if isinstance(exc, errors.PeerFloodError):
        return "Telegram ограничил отправку с этого аккаунта. Проверьте аккаунт в Telegram."
    if isinstance(exc, errors.RPCError):
        return f"Telegram отклонил запрос ({type(exc).__name__})."
    return f"Не удалось выполнить запрос ({type(exc).__name__}). Проверьте соединение."


@dataclass
class Post:
    id: int
    date: datetime
    text: str
    url: str
    author: int | None


def read_post(message, source):
    text = message.raw_text or ""
    links = []
    for entity, label in message.get_entities_text():
        if isinstance(entity, types.MessageEntityTextUrl):
            links.append(f"{label} → {entity.url}")
        elif isinstance(entity, types.MessageEntityMentionName):
            links.append(f"{label} → tg://user?id={entity.user_id}")
    for row in getattr(message.reply_markup, "rows", []):
        for button in row.buttons:
            if getattr(button, "url", None):
                links.append(f"{button.text} → {button.url}")
    if links:
        text = "\n".join([text, *links])
    raw_id, peer_type = utils.resolve_id(source["id"])
    if source["username"]:
        url = f"https://t.me/{source['username']}/{message.id}"
    elif peer_type == types.PeerChannel:
        url = f"https://t.me/c/{raw_id}/{message.id}"
    else:
        url = f"tg://openmessage?chat_id={raw_id}&message_id={message.id}"
    author = None
    if (
        isinstance(message.from_id, types.PeerUser)
        and not message.fwd_from
        and not message.post
    ):
        author = message.from_id.user_id
    return Post(message.id, message.date, text, url, author)


def normalize_target(value):
    value = value.strip()
    if re.fullmatch(r"id:[1-9]\d{0,18}", value):
        return value
    match = re.fullmatch(
        r"(?:(?:https?://)?(?:t\.me|telegram\.me)/|tg://resolve\?domain=|@)?([a-zA-Z][a-zA-Z0-9_]{2,31})/?",
        value,
    )
    if not match:
        raise ValueError("Укажите @username или личную ссылку t.me получателя.")
    return "@" + match[1].lower()


class Telegram:
    def __init__(self, directory, api_id, api_hash):
        self.directory = directory
        self.client = None
        if (
            re.fullmatch(r"[0-9]{1,10}", api_id)
            and 0 < int(api_id) < 2**31
            and api_hash
        ):
            self.client = self.make_client(api_id, api_hash)
        self.user = ""
        self.state = "offline"
        self.error = ""
        self.qr_image = ""
        self.qr_number = 0
        self.login_task = None
        self.lock = asyncio.Lock()

    def make_client(self, api_id, api_hash):
        return TelegramClient(
            str(self.directory / "telegram"),
            int(api_id),
            api_hash,
            request_retries=1,
            connection_retries=1,
            flood_sleep_threshold=0,
            raise_last_call_error=True,
        )

    async def connect(self):
        if not self.client:
            raise ValueError(
                "Откройте «Аккаунт» и укажите параметры приложения Telegram."
            )
        if not self.client.is_connected():
            await asyncio.wait_for(self.client.connect(), timeout=18)

    def signed_in(self, user):
        self.user = utils.get_display_name(user) or str(user.id)
        self.state, self.error, self.qr_image = "ready", "", ""

    async def restore(self):
        while self.client:
            async with self.lock:
                if self.state != "offline":
                    return
                try:
                    await self.connect()
                    user = await self.client.get_me()
                    self.error = ""
                    if user:
                        self.signed_in(user)
                    return
                except (OSError, errors.ServerError) as exc:
                    self.error = describe(exc)
                except (errors.RPCError, ValueError, RuntimeError) as exc:
                    self.error = describe(exc)
                    return
            await asyncio.sleep(30)

    async def start_qr(self, credentials=None):
        async with self.lock:
            if credentials is not None:
                api_id, api_hash = credentials
                if not re.fullmatch(r"[1-9][0-9]{0,9}", api_id) or int(api_id) >= 2**31:
                    raise ValueError(
                        "API ID должен быть положительным целым числом Telegram."
                    )
                if not re.fullmatch(r"[0-9a-fA-F]{32}", api_hash):
                    raise ValueError(
                        "API hash должен содержать 32 шестнадцатеричных символа."
                    )
                if self.state not in {"offline", "expired"}:
                    raise ValueError("Вход уже выполняется или аккаунт подключён.")
                if self.client:
                    await self.client.disconnect()
                self.client = self.make_client(api_id, api_hash)
            if self.state in {"ready", "qr", "password"}:
                return
            try:
                await self.connect()
                if user := await self.client.get_me():
                    self.signed_in(user)
                    return
                qr = await self.client.qr_login()
            except errors.RPCError as exc:
                self.state, self.error = "offline", describe(exc)
                raise
            except (OSError, RuntimeError, ValueError) as exc:
                self.state, self.error = "offline", describe(exc)
                raise ValueError(self.error) from exc
            buf = io.BytesIO()
            qrcode.make(qr.url, image_factory=SvgPathImage).save(buf)
            self.qr_image = (
                "data:image/svg+xml;base64," + base64.b64encode(buf.getvalue()).decode()
            )
            self.state, self.error = "qr", ""
            self.qr_number += 1
            self.login_task = asyncio.create_task(self.wait_qr(qr))

    async def wait_qr(self, qr):
        try:
            self.signed_in(await qr.wait())
        except errors.SessionPasswordNeededError:
            self.state = "password"
        except (TimeoutError, errors.AuthTokenExpiredError):
            self.state, self.error = "expired", ""
        except (errors.RPCError, OSError, ValueError, TypeError, RuntimeError) as exc:
            self.state, self.error = "offline", describe(exc)
        finally:
            self.qr_image = ""

    async def password(self, value):
        async with self.lock:
            if self.state != "password":
                raise ValueError("Начните вход по QR-коду.")
            self.signed_in(await self.client.sign_in(password=value))

    async def close(self):
        if self.login_task:
            self.login_task.cancel()
            await asyncio.gather(self.login_task, return_exceptions=True)
        if self.client:
            await self.client.disconnect()

    async def dialogs(self):
        return [
            (d.id, d.name)
            async for d in self.client.iter_dialogs()
            if d.is_group or d.is_channel
        ]

    async def source(self, value):
        value = value.strip()
        if re.fullmatch(r"-[1-9]\d{0,18}", value):
            ref = int(value)
        else:
            if value.startswith(("https://", "http://", "t.me/", "telegram.me/")):
                parsed = urlparse(value if "://" in value else "https://" + value)
                if parsed.hostname not in {"t.me", "telegram.me"}:
                    raise ValueError("Укажите ссылку Telegram или @username чата.")
                value = parsed.path.strip("/")
            if value.startswith(("+", "joinchat/")):
                token = value.removeprefix("+").removeprefix("joinchat/")
                invite = await self.client(
                    functions.messages.CheckChatInviteRequest(token)
                )
                if not isinstance(invite, types.ChatInviteAlready):
                    raise ValueError(
                        "Сначала вступите в закрытый чат в Telegram и выберите его из диалогов."
                    )
                ref = invite.chat
            elif re.fullmatch(r"c/\d+(?:/\d+)?", value):
                ref = utils.get_peer_id(types.PeerChannel(int(value.split("/")[1])))
            elif re.fullmatch(r"@?[A-Za-z][\w]{2,31}(?:/\d+)?", value, re.ASCII):
                ref = value.split("/")[0]
            else:
                raise ValueError(
                    "Не удалось распознать чат. Вставьте @username или ссылку t.me."
                )
        entity = await self.client.get_entity(ref)
        if not isinstance(entity, (types.Chat, types.Channel)) or getattr(
            entity, "deactivated", False
        ):
            raise ValueError("Добавьте канал или группу с вакансиями.")
        return (
            utils.get_peer_id(entity),
            entity.title,
            getattr(entity, "username", None),
        )

    async def posts(self, source):
        options = {"reverse": True}
        if source["cursor"]:
            options["min_id"] = source["cursor"]
        else:
            options["offset_date"] = datetime.fromtimestamp(source["start_at"], UTC)
        async for message in self.client.iter_messages(source["id"], **options):
            yield read_post(message, source)

    async def recipient(self, address):
        if address == "me":
            user = await self.client.get_me()
            if user is None:
                self.user, self.state = "", "offline"
                raise ValueError(
                    "Сессия Telegram завершилась. Подключите аккаунт повторно."
                )
            return user
        target = normalize_target(address)
        ref = int(target[3:]) if target.startswith("id:") else target
        try:
            entity = await self.client.get_entity(ref)
        except ValueError as exc:
            raise ValueError(
                "Не удалось открыть контакт. Укажите доступный @username."
            ) from exc
        if (
            not isinstance(entity, types.User)
            or entity.bot
            or entity.deleted
            or entity.is_self
        ):
            raise ValueError(
                "Адрес для отклика должен вести к личному аккаунту получателя."
            )
        return entity

    async def prepare(self, target, filename, original):
        peer = await self.recipient(target)
        file = await self.client.upload_file(original, file_name=filename)
        media = types.InputMediaUploadedDocument(
            file=file,
            mime_type=mimetypes.guess_type(filename)[0] or "application/octet-stream",
            attributes=[types.DocumentAttributeFilename(filename)],
            force_file=True,
        )
        return peer, media

    async def deliver(self, peer, media, letter, random_id):
        await self.client(
            functions.messages.SendMediaRequest(
                peer=peer, media=media, message=letter, random_id=random_id
            )
        )
