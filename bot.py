import asyncio
import hmac
import io
import logging
import os
import re
import tempfile
from email.message import Message as EmailMessage
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import unquote, urljoin, urlparse
from urllib.request import Request, urlopen

import yt_dlp
from aiohttp import web
from telegram import MessageEntity, Update
from telegram.constants import ChatAction
from telegram.ext import Application, CommandHandler, MessageHandler, ContextTypes, filters

logging.basicConfig(format="%(asctime)s %(levelname)s %(name)s: %(message)s", level=logging.INFO)
logger = logging.getLogger(__name__)

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
WEBHOOK_SECRET = os.getenv("WEBHOOK_SECRET", "").strip()
RENDER_EXTERNAL_URL = os.getenv("RENDER_EXTERNAL_URL", "").strip().rstrip("/")
PORT = int(os.getenv("PORT", "10000"))
MAX_FILE_SIZE_MB = int(os.getenv("MAX_FILE_SIZE_MB", "4096"))
TELEGRAM_MAX_UPLOAD_BYTES = 50 * 1024 * 1024
TELEGRAM_PART_BYTES = 49 * 1024 * 1024
ALLOWED_USERS = {
    int(value.strip())
    for value in os.getenv("ALLOWED_USERS", "").split(",")
    if value.strip().isdigit()
}
URL_RE = re.compile(r"https?://[^\s<>\]\)]+", re.IGNORECASE)
ALLOWED_HOSTS = {
    "mediafire.com", "www.mediafire.com",
    "terabox.com", "www.terabox.com",
    "terabox.app", "www.terabox.app",
    "1024terabox.com", "www.1024terabox.com",
    "teraboxapp.com", "www.teraboxapp.com",
}


def authorized(user_id: int | None) -> bool:
    return user_id is not None and user_id in ALLOWED_USERS


def platform_for(url: str) -> str | None:
    host = (urlparse(url).hostname or "").lower()
    if host not in ALLOWED_HOSTS:
        return None
    return "MediaFire" if "mediafire" in host else "TeraBox"


async def deny(update: Update) -> bool:
    user = update.effective_user
    if not authorized(user.id if user else None):
        if update.effective_message:
            await update.effective_message.reply_text("Este bot es privado. Tu ID no está autorizado.")
        return True
    return False


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if await deny(update):
        return
    await update.effective_message.reply_text(
        "¡Hola! Estás autorizado para usar este bot.\n\n"
        "Envíame un enlace público de MediaFire o TeraBox.\n"
        "Usa /id para consultar tu ID y /ayuda para ver las instrucciones."
    )


async def show_id(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    if user:
        await update.effective_message.reply_text(f"Tu ID de Telegram es: {user.id}")


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if await deny(update):
        return
    await update.effective_message.reply_text(
        "Envía un enlace público de MediaFire o TeraBox.\n"
        f"Tamaño máximo de descarga: {MAX_FILE_SIZE_MB} MB.\n"
        "Los archivos grandes se envían divididos en partes para respetar el límite de Telegram.\n"
        "No se admiten enlaces que requieran iniciar sesión ni se eluden CAPTCHA, contraseñas o restricciones de acceso."
    )


class MediaFireButtonParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.download_url: str | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag.lower() != "a":
            return
        values = dict(attrs)
        if values.get("id") == "downloadButton" and values.get("href"):
            self.download_url = values["href"]


def mediafire_direct_url(url: str) -> str:
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    if host not in {"mediafire.com", "www.mediafire.com"}:
        raise RuntimeError("El enlace no es una página válida de MediaFire.")

    request = Request(url, headers={"User-Agent": "Mozilla/5.0 (compatible; BotDownload/1.0)"})
    with urlopen(request, timeout=40) as response:
        page_url = response.geturl()
        final_host = (urlparse(page_url).hostname or "").lower()
        if final_host not in {"mediafire.com", "www.mediafire.com"}:
            raise RuntimeError("MediaFire redirigió a un dominio inesperado.")
        html = response.read(8 * 1024 * 1024).decode("utf-8", errors="replace")

    parser = MediaFireButtonParser()
    parser.feed(html)
    if not parser.download_url:
        raise RuntimeError(
            "MediaFire no mostró el botón de descarga. El enlace puede estar protegido "
            "o la página de MediaFire pudo haber cambiado."
        )

    direct_url = urljoin(page_url, parser.download_url)
    direct_host = (urlparse(direct_url).hostname or "").lower()
    if not (direct_host == "mediafire.com" or direct_host.endswith(".mediafire.com")):
        raise RuntimeError("La dirección de descarga de MediaFire no es válida.")
    return direct_url


def safe_filename(value: str) -> str:
    name = Path(unquote(value)).name
    name = re.sub(r'[\\/:*?"<>|\x00-\x1f]', "_", name).strip(" .")
    return name[:180] or "mediafire_download.bin"


def mediafire_download(url: str, folder: str) -> Path:
    direct_url = mediafire_direct_url(url)
    request = Request(direct_url, headers={"User-Agent": "Mozilla/5.0 (compatible; BotDownload/1.0)"})
    with urlopen(request, timeout=60) as response:
        final_host = (urlparse(response.geturl()).hostname or "").lower()
        if not (final_host == "mediafire.com" or final_host.endswith(".mediafire.com")):
            raise RuntimeError("El servidor de descarga no pertenece a MediaFire.")

        header = EmailMessage()
        header["content-disposition"] = response.headers.get("Content-Disposition", "")
        filename = header.get_filename() or Path(urlparse(response.geturl()).path).name or "mediafire_download.bin"
        target = Path(folder) / safe_filename(filename)

        declared_size = response.headers.get("Content-Length")
        if declared_size and int(declared_size) > MAX_FILE_SIZE_MB * 1024 * 1024:
            raise RuntimeError(f"El archivo supera el límite de {MAX_FILE_SIZE_MB} MB.")

        total = 0
        with target.open("wb") as output:
            while True:
                chunk = response.read(1024 * 1024)
                if not chunk:
                    break
                total += len(chunk)
                if total > MAX_FILE_SIZE_MB * 1024 * 1024:
                    output.close()
                    target.unlink(missing_ok=True)
                    raise RuntimeError(f"El archivo supera el límite de {MAX_FILE_SIZE_MB} MB.")
                output.write(chunk)

    if total == 0:
        target.unlink(missing_ok=True)
        raise RuntimeError("MediaFire devolvió un archivo vacío.")
    return target


def download_file(url: str, folder: str) -> Path:
    limit_bytes = MAX_FILE_SIZE_MB * 1024 * 1024
    opts = {
        "outtmpl": str(Path(folder) / "%(title).120B.%(ext)s"),
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "socket_timeout": 60,
        "retries": 2,
        "max_filesize": limit_bytes,
        "overwrites": False,
    }
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=True)
            requested = info.get("requested_downloads") or []
            candidate = requested[0].get("filepath") if requested else ydl.prepare_filename(info)
            path = Path(candidate)
            if not path.exists():
                files = [p for p in Path(folder).iterdir() if p.is_file()]
                if not files:
                    raise RuntimeError("No se encontró el archivo descargado.")
                path = max(files, key=lambda p: p.stat().st_mtime)
            if path.stat().st_size > limit_bytes:
                path.unlink(missing_ok=True)
                raise RuntimeError(f"El archivo supera el límite de {MAX_FILE_SIZE_MB} MB.")
            return path
    except Exception:
        if platform_for(url) != "MediaFire":
            raise
        for partial in Path(folder).iterdir():
            if partial.is_file():
                partial.unlink(missing_ok=True)
        logger.info("yt-dlp no pudo resolver MediaFire; usando el descargador alternativo.")
        return mediafire_download(url, folder)


async def send_download_in_parts(message, context, path: Path) -> None:
    size = path.stat().st_size
    if size <= TELEGRAM_MAX_UPLOAD_BYTES:
        with path.open("rb") as file_obj:
            await context.bot.send_document(
                chat_id=message.chat_id,
                document=file_obj,
                filename=path.name,
                read_timeout=600,
                write_timeout=600,
                connect_timeout=30,
                pool_timeout=30,
            )
        return

    part_count = (size + TELEGRAM_PART_BYTES - 1) // TELEGRAM_PART_BYTES
    await message.reply_text(
        f"El archivo pesa {size / (1024 ** 3):.2f} GiB. Telegram limita cada documento "
        f"a 50 MB; lo enviaré dividido en {part_count} partes. Descarga todas las partes."
    )
    with path.open("rb") as source:
        for index in range(1, part_count + 1):
            chunk = source.read(TELEGRAM_PART_BYTES)
            if not chunk:
                break
            part_file = io.BytesIO(chunk)
            part_file.name = f"{path.name}.part{index:03d}"
            await context.bot.send_document(
                chat_id=message.chat_id,
                document=part_file,
                filename=part_file.name,
                caption=f"Parte {index}/{part_count}",
                read_timeout=600,
                write_timeout=600,
                connect_timeout=30,
                pool_timeout=30,
            )
            await asyncio.sleep(1.1)

    await message.reply_text(
        "Para reconstruir el archivo, coloca todas las partes en la misma carpeta y únelas en orden.\n"
        "Windows: copy /b nombre.part001+nombre.part002+... archivo_final\n"
        "Linux/macOS: cat nombre.part* > archivo_final"
    )


async def handle_link(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if await deny(update):
        return
    message = update.effective_message
    raw_text = message.text or ""
    url = None
    for entity in message.entities or []:
        if entity.type == MessageEntity.TEXT_LINK and entity.url:
            url = entity.url
            break
        if entity.type == MessageEntity.URL:
            url = message.parse_entity(entity)
            break

    if not url:
        markdown_match = re.search(r"\[[^\]]*\]\((https?://[^)\s]+)\)", raw_text, re.IGNORECASE)
        match = markdown_match or URL_RE.search(raw_text)
        if match:
            url = (match.group(1) if markdown_match else match.group(0)).strip().rstrip(".,);]")

    if not url:
        await message.reply_text("Envíame un enlace público de MediaFire o TeraBox.")
        return

    url_match = URL_RE.search(url)
    if url_match:
        url = url_match.group(0).strip().rstrip(".,);]")
    url = url.replace(r"\&", "&").replace("&amp;", "&")

    platform = platform_for(url)
    if not platform:
        await message.reply_text("Por ahora solo acepto enlaces de MediaFire y TeraBox.")
        return

    status = await message.reply_text(
        f"Enlace de {platform} recibido. Descargando (máximo {MAX_FILE_SIZE_MB} MB)..."
    )
    try:
        with tempfile.TemporaryDirectory(prefix="bot-download-") as temp_dir:
            await context.bot.send_chat_action(chat_id=message.chat_id, action=ChatAction.TYPING)
            path = await asyncio.to_thread(download_file, url, temp_dir)
            await status.edit_text("Descarga completada. Preparando el envío por Telegram...")
            await send_download_in_parts(message, context, path)
            await status.delete()
    except Exception as exc:
        logger.warning("Download/send failed for %s: %s", platform, exc)
        await status.edit_text(
            "No se pudo completar la descarga o el envío. Puede que el enlace requiera acceso, "
            "la plataforma haya cambiado o el servidor no tenga espacio suficiente. "
            "Revisa también el límite configurado y el espacio disponible en Render."
        )


async def health(request: web.Request) -> web.Response:
    return web.Response(text="Bot descargador activo", status=200)


async def telegram_webhook(request: web.Request) -> web.Response:
    if not hmac.compare_digest(
        request.headers.get("X-Telegram-Bot-Api-Secret-Token", ""),
        WEBHOOK_SECRET,
    ):
        raise web.HTTPUnauthorized(text="Invalid webhook secret")
    try:
        payload = await request.json()
        update = Update.de_json(payload, request.app["telegram"].bot)
        request.app["telegram"].update_queue.put_nowait(update)
    except Exception:
        logger.exception("No se pudo procesar la actualización de Telegram")
        raise web.HTTPBadRequest(text="Invalid update")
    return web.Response(text="ok")


async def on_startup(server: web.Application) -> None:
    if not BOT_TOKEN:
        raise RuntimeError("Falta configurar la variable BOT_TOKEN.")
    if not WEBHOOK_SECRET:
        raise RuntimeError("Falta configurar WEBHOOK_SECRET en Render.")
    if not ALLOWED_USERS:
        raise RuntimeError("ALLOWED_USERS está vacío. Añade al menos un ID autorizado.")
    if not RENDER_EXTERNAL_URL:
        raise RuntimeError("Render no proporcionó RENDER_EXTERNAL_URL.")

    telegram_app = Application.builder().token(BOT_TOKEN).build()
    telegram_app.add_handler(CommandHandler("start", start))
    telegram_app.add_handler(CommandHandler("id", show_id))
    telegram_app.add_handler(CommandHandler("ayuda", help_command))
    telegram_app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_link))

    await telegram_app.initialize()
    await telegram_app.start()
    server["telegram"] = telegram_app
    await telegram_app.bot.set_webhook(
        url=f"{RENDER_EXTERNAL_URL}/telegram",
        secret_token=WEBHOOK_SECRET,
        allowed_updates=Update.ALL_TYPES,
    )
    logger.info("Webhook configurado en %s/telegram", RENDER_EXTERNAL_URL)


async def on_cleanup(server: web.Application) -> None:
    telegram_app = server.get("telegram")
    if telegram_app:
        await telegram_app.stop()
        await telegram_app.shutdown()


def create_server() -> web.Application:
    server = web.Application(client_max_size=1024 * 1024)
    server.router.add_get("/", health)
    server.router.add_post("/telegram", telegram_webhook)
    server.on_startup.append(on_startup)
    server.on_cleanup.append(on_cleanup)
    return server


if __name__ == "__main__":
    web.run_app(create_server(), host="0.0.0.0", port=PORT)
