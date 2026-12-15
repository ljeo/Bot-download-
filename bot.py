import asyncio
import hmac
import logging
import os
import re
import tempfile
from pathlib import Path
from urllib.parse import urlparse

import yt_dlp
from aiohttp import web
from telegram import MessageEntity, Update
from telegram.constants import ChatAction
from telegram.ext import Application, CommandHandler, MessageHandler, ContextTypes, filters

logging.basicConfig(
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger(__name__)

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
WEBHOOK_SECRET = os.getenv("WEBHOOK_SECRET", "").strip()
RENDER_EXTERNAL_URL = os.getenv("RENDER_EXTERNAL_URL", "").strip().rstrip("/")
PORT = int(os.getenv("PORT", "10000"))
MAX_FILE_SIZE_MB = int(os.getenv("MAX_FILE_SIZE_MB", "45"))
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
            await update.effective_message.reply_text(
                "Este bot es privado. Tu ID no está autorizado."
            )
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
        f"Tamaño máximo configurado: {MAX_FILE_SIZE_MB} MB.\n"
        "No se admiten enlaces que requieran iniciar sesión ni se eluden "
        "CAPTCHA, contraseñas o restricciones de acceso."
    )


def download_file(url: str, folder: str) -> Path:
    opts = {
        "outtmpl": str(Path(folder) / "%(title).120B.%(ext)s"),
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "socket_timeout": 30,
        "retries": 1,
        "max_filesize": MAX_FILE_SIZE_MB * 1024 * 1024,
        "overwrites": False,
    }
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
        if path.stat().st_size > MAX_FILE_SIZE_MB * 1024 * 1024:
            path.unlink(missing_ok=True)
            raise RuntimeError(f"El archivo supera el límite de {MAX_FILE_SIZE_MB} MB.")
        return path


async def handle_link(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if await deny(update):
        return
    message = update.effective_message
    raw_text = message.text or ""
    # Telegram puede entregar enlaces ocultos como entidades TEXT_LINK:
    # el texto visible no contiene la URL real, que está en entity.url.
    url = None
    for entity in message.entities or []:
        if entity.type == MessageEntity.TEXT_LINK and entity.url:
            url = entity.url
            break
        if entity.type == MessageEntity.URL:
            url = message.parse_entity(entity)
            break

    # Compatibilidad con enlaces pegados como texto o formato Markdown literal.
    if not url:
        markdown_match = re.search(r"\[[^\]]*\]\((https?://[^)\s]+)\)", raw_text, re.IGNORECASE)
        match = markdown_match or URL_RE.search(raw_text)
        if match:
            url = (match.group(1) if markdown_match else match.group(0)).strip().rstrip(".,);]")

    if not url:
        await message.reply_text("Envíame un enlace público de MediaFire o TeraBox.")
        return

    # Normaliza también las URLs procedentes de entidades Telegram:
    # algunas pueden contener el Markdown completo en lugar de la URL limpia.
    url_match = URL_RE.search(url)
    if url_match:
        url = url_match.group(0).strip().rstrip(".,);]")
    url = url.replace(r"\&", "&").replace("&amp;", "&")

    platform = platform_for(url)
    if not platform:
        await message.reply_text("Por ahora solo acepto enlaces de MediaFire y TeraBox.")
        return

    status = await message.reply_text(
        f"Enlace de {platform} recibido. Comprobando si se puede descargar..."
    )
    try:
        with tempfile.TemporaryDirectory(prefix="bot-download-") as temp_dir:
            await context.bot.send_chat_action(
                chat_id=message.chat_id, action=ChatAction.TYPING
            )
            path = await asyncio.to_thread(download_file, url, temp_dir)
            await status.edit_text("Descarga completada. Enviando archivo por Telegram...")
            with path.open("rb") as file_obj:
                await context.bot.send_document(
                    chat_id=message.chat_id,
                    document=file_obj,
                    filename=path.name,
                    read_timeout=120,
                    write_timeout=120,
                )
            await status.delete()
    except Exception as exc:
        logger.warning("Download failed for %s: %s", platform, exc)
        await status.edit_text(
            "No se pudo descargar este enlace. Puede que la plataforma no lo admita, "
            "que el enlace requiera acceso o que exceda los límites configurados."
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
    server["telegram"] = telegram_app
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
