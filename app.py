import asyncio
import html
import json
import logging
import mimetypes
import os
import re
import socket
import stat
import shutil
import subprocess
import threading
import zipfile
import tempfile
import time
from email.message import Message
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import parse_qs, unquote, urljoin, urlparse
from ipaddress import ip_address

import requests
from aiohttp import ClientSession, ClientTimeout, web
from pyrogram import Client, filters
from pyrogram.enums import ChatAction, ParseMode
from pyrogram.errors import FloodWait, MessageNotModified, RPCError
from pyrogram.handlers import MessageHandler

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
log = logging.getLogger("bot-download")


async def safe_edit_text(message, text, *args, **kwargs):
    """Ignore Telegram's harmless duplicate-edit response; propagate real errors."""
    try:
        return await message.edit_text(text, *args, **kwargs)
    except MessageNotModified:
        return None

def log_cgroup_memory(stage):
    """Log container memory without changing download or conversion behavior."""
    try:
        current_path = Path("/sys/fs/cgroup/memory.current")
        limit_path = Path("/sys/fs/cgroup/memory.max")
        if current_path.is_file() and limit_path.is_file():
            current = int(current_path.read_text().strip())
            raw_limit = limit_path.read_text().strip()
            limit = int(raw_limit) if raw_limit != "max" else 0
        else:
            current_path = Path("/sys/fs/cgroup/memory/memory.usage_in_bytes")
            limit_path = Path("/sys/fs/cgroup/memory/memory.limit_in_bytes")
            if not current_path.is_file() or not limit_path.is_file():
                return
            current = int(current_path.read_text().strip())
            limit = int(limit_path.read_text().strip())
        limit_text = f"{limit / 1024 / 1024:.1f} MiB" if limit else "sin límite detectado"
        log.info(
            "Container memory at %s: %.1f MiB / %s",
            stage, current / 1024 / 1024, limit_text,
        )
    except Exception:
        log.debug("No se pudo leer el uso de memoria del contenedor", exc_info=True)

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
API_ID = int(os.getenv("API_ID", "0"))
API_HASH = os.getenv("API_HASH", "").strip()
PORT = int(os.getenv("PORT", "10000"))
MAX_FILE_SIZE_MB = int(os.getenv("MAX_FILE_SIZE_MB", "4096"))
MAX_DOWNLOAD_BYTES = MAX_FILE_SIZE_MB * 1024 * 1024
MAX_TELEGRAM_VIDEO_BYTES = 2 * 1024 * 1024 * 1024
AUTHORIZED_USER_IDS = [
    int(x.strip()) for x in os.getenv("ALLOWED_USERS", "").split(",")
    if x.strip().isdigit()
]
ALLOWED_USERS = set(AUTHORIZED_USER_IDS)
# If OWNER_ID is not set, the first ID in ALLOWED_USERS is the owner.
OWNER_ID = int(os.getenv("OWNER_ID", "0") or "0") or (
    AUTHORIZED_USER_IDS[0] if AUTHORIZED_USER_IDS else 0
)
WELCOME_CONFIG_FILE = Path(os.getenv("WELCOME_CONFIG_FILE", "welcome.json"))
VIDEO_EXTENSIONS = {
    ".mp4", ".m4v", ".mov", ".mkv", ".webm", ".avi", ".mpeg",
    ".mpg", ".3gp", ".ts", ".m2ts", ".wmv", ".flv",
}
USER_AGENT = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/124 Safari/537.36"

# Serialize memory-intensive torrent and FFmpeg work on the 512 MiB Render plan.
# This does not affect direct downloads such as MEGA or MediaFire.
HEAVY_WORK_LOCK = threading.BoundedSemaphore(1)



def get_video_metadata_and_thumbnail(video_path, folder):
    """Read video metadata and create a Telegram-compatible JPEG thumbnail."""
    metadata = {"duration": 0, "width": 0, "height": 0, "thumb": None}
    try:
        probe = subprocess.run(
            [
                "ffprobe", "-v", "error", "-show_entries",
                "format=duration:stream=width,height",
                "-of", "json", str(video_path),
            ],
            capture_output=True, text=True, timeout=30, check=True,
        )
        data = json.loads(probe.stdout or "{}")
        duration = float((data.get("format") or {}).get("duration") or 0)
        streams = data.get("streams") or []
        video_stream = next(
            (stream for stream in streams if stream.get("width") and stream.get("height")),
            {},
        )
        metadata["duration"] = max(int(duration), 0)
        metadata["width"] = int(video_stream.get("width") or 0)
        metadata["height"] = int(video_stream.get("height") or 0)

        # Sample a little into the video rather than always taking a possibly
        # black opening frame. Telegram accepts a small JPEG thumbnail.
        seek = min(max(duration * 0.1, 1.0), 10.0) if duration > 0 else 1.0
        thumb_path = Path(folder) / (Path(video_path).stem + "_thumb.jpg")
        subprocess.run(
            [
                "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
                "-ss", str(seek), "-i", str(video_path),
                "-frames:v", "1", "-vf", "scale=320:-2", "-threads", "1",
                "-q:v", "3", str(thumb_path),
            ],
            capture_output=True, text=True, timeout=45, check=True,
        )
        if thumb_path.is_file() and 0 < thumb_path.stat().st_size <= 200 * 1024:
            metadata["thumb"] = str(thumb_path)
    except Exception:
        log.exception("No se pudieron preparar los metadatos o la miniatura del vídeo")
    return metadata

def _convert_video_to_mp4(video_path, folder, progress_callback=None):
    """Convert non-MP4 document videos to MP4 and report FFmpeg progress."""
    video_path = Path(video_path)
    output_path = Path(folder) / f"{video_path.stem}_converted.mp4"
    process = None
    try:
        probe = subprocess.run(
            [
                "ffprobe", "-v", "error", "-show_entries",
                "format=duration:stream=codec_type,codec_name",
                "-of", "json", str(video_path),
            ],
            capture_output=True, text=True, timeout=30, check=True,
        )
        probe_data = json.loads(probe.stdout or "{}")
        duration = max(
            0.0, float((probe_data.get("format") or {}).get("duration") or 0)
        )
        streams = probe_data.get("streams") or []
        video_codec = next(
            (stream.get("codec_name") for stream in streams
             if stream.get("codec_type") == "video"), None
        )
        audio_codecs = [
            stream.get("codec_name") for stream in streams
            if stream.get("codec_type") == "audio"
        ]
        # Avoid a costly re-encode when streams are already MP4-compatible.
        can_remux = video_codec == "h264" and all(
            codec == "aac" for codec in audio_codecs
        )
        command = [
            "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
            "-i", str(video_path),
            "-map", "0:v:0", "-map", "0:a?",
        ]
        if can_remux:
            command.extend(["-c:v", "copy", "-c:a", "copy"])
        else:
            command.extend([
                "-c:v", "libx264", "-threads", "1", "-filter_threads", "1",
                "-filter_complex_threads", "1", "-preset", "ultrafast", "-crf", "23",
                "-c:a", "aac", "-b:a", "128k",
            ])
        command.extend([
            "-movflags", "+faststart", "-progress", "pipe:1", "-nostats",
            str(output_path),
        ])
        process = subprocess.Popen(
            command, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            text=True, bufsize=1,
        )
        last_report = 0.0

        def read_ffmpeg_progress():
            nonlocal last_report
            try:
                for line in process.stdout:
                    if line.startswith("out_time_ms=") and progress_callback:
                        try:
                            elapsed = int(line.split("=", 1)[1].strip()) / 1_000_000
                            now = time.monotonic()
                            if now - last_report >= 2:
                                percent = min(99.9, elapsed * 100.0 / duration) if duration else 0.0
                                progress_callback(percent, elapsed, duration)
                                last_report = now
                        except (ValueError, TypeError):
                            pass
            except Exception:
                log.debug("No se pudo leer el progreso de FFmpeg", exc_info=True)

        progress_reader = threading.Thread(
            target=read_ffmpeg_progress, name="ffmpeg-progress", daemon=True
        )
        progress_reader.start()
        try:
            return_code = process.wait(timeout=1800)
        except subprocess.TimeoutExpired as exc:
            process.kill()
            process.wait()
            progress_reader.join(timeout=5)
            raise RuntimeError(
                "FFmpeg superó el límite de 30 minutos de conversión."
            ) from exc
        progress_reader.join(timeout=10)
        if return_code != 0:
            raise RuntimeError(f"FFmpeg terminó con código {return_code}. El vídeo puede usar un códec no compatible.")
        if not output_path.is_file() or output_path.stat().st_size == 0:
            raise RuntimeError("FFmpeg no generó un MP4 válido.")
        if output_path.stat().st_size > MAX_DOWNLOAD_BYTES:
            raise RuntimeError("El MP4 convertido supera el límite de tamaño configurado.")
        if progress_callback:
            progress_callback(100.0, duration, duration)
        return output_path
    except Exception:
        if process and process.poll() is None:
            process.kill()
            process.wait()
        output_path.unlink(missing_ok=True)
        log.exception("No se pudo convertir el vídeo documental a MP4")
        raise


def convert_video_to_mp4(
    video_path, folder, progress_callback=None, started_callback=None, job_id="unknown"
):
    """Run one memory-intensive conversion at a time, shared with torrent work."""
    log.info("Conversión %s: esperando turno de FFmpeg", job_id)
    with HEAVY_WORK_LOCK:
        log.info("Conversión %s: turno adquirido; iniciando FFmpeg", job_id)
        log_cgroup_memory("antes de conversión FFmpeg")
        if started_callback:
            started_callback()
        try:
            result = _convert_video_to_mp4(video_path, folder, progress_callback)
            log.info(
                "Conversión %s completada: %s bytes",
                job_id, result.stat().st_size,
            )
            return result
        except Exception:
            log.exception("Conversión %s fallida", job_id)
            raise
        finally:
            log_cgroup_memory("después de conversión FFmpeg")
            log.info("Conversión %s: turno FFmpeg liberado", job_id)


def is_authorized(user_id):
    # Public bot: any real Telegram user may use download and archive features.
    # Owner-only welcome configuration remains protected by is_owner().
    return user_id is not None


def is_owner(user_id):
    if user_id is None:
        return False
    return user_id == OWNER_ID


def load_welcome_config():
    try:
        with WELCOME_CONFIG_FILE.open("r", encoding="utf-8") as source:
            data = json.load(source)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError, TypeError):
        return {}


def save_welcome_config(data):
    WELCOME_CONFIG_FILE.parent.mkdir(parents=True, exist_ok=True)
    temporary = WELCOME_CONFIG_FILE.with_suffix(WELCOME_CONFIG_FILE.suffix + ".tmp")
    with temporary.open("w", encoding="utf-8") as target:
        json.dump(data, target, ensure_ascii=False)
    temporary.replace(WELCOME_CONFIG_FILE)


def safe_name(name):
    name = Path(unquote(name or "")).name
    name = re.sub(r'[\\/:*?"<>|\x00-\x1f]', "_", name).strip(" .")
    return (name[:180] or "download.bin")


def validate_public_url(url):
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise RuntimeError("Solo se permiten enlaces HTTP o HTTPS.")
    host = parsed.hostname.lower().rstrip(".")
    if host in {"localhost", "localhost.localdomain"} or host.endswith(".localhost"):
        raise RuntimeError("El enlace apunta a un destino local no permitido.")
    try:
        addresses = {ip_address(item[4][0]) for item in socket.getaddrinfo(host, None)}
    except socket.gaierror as exc:
        raise RuntimeError("No se pudo resolver el servidor del enlace.") from exc
    if not addresses or any(
        ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_unspecified
        for ip in addresses
    ):
        raise RuntimeError("El enlace apunta a una dirección de red no pública.")
    return parsed


class MediaFireParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.href = None

    def handle_starttag(self, tag, attrs):
        if tag.lower() == "a":
            values = dict(attrs)
            if values.get("id") == "downloadButton":
                self.href = values.get("href")


def is_mediafire_host(host):
    host = (host or "").lower().rstrip(".")
    return host == "mediafire.com" or host.endswith(".mediafire.com")


def mediafire_direct_url(url):
    parsed = validate_public_url(url)
    if not is_mediafire_host(parsed.hostname):
        raise RuntimeError("El enlace no pertenece a MediaFire.")
    response = requests.get(url, headers={"User-Agent": USER_AGENT}, timeout=45)
    response.raise_for_status()
    final = urlparse(response.url)
    if not is_mediafire_host(final.hostname):
        raise RuntimeError("MediaFire redirigió a un dominio inesperado.")
    parser = MediaFireParser()
    parser.feed(response.text)
    if not parser.href:
        raise RuntimeError("No se encontró el botón de descarga de MediaFire.")
    direct = urljoin(response.url, parser.href)
    validate_public_url(direct)
    return direct


def google_drive_url(url):
    parsed = urlparse(url)
    file_id = None
    match = re.search(r"/file/d/([\w-]+)", parsed.path)
    if match:
        file_id = match.group(1)
    if not file_id:
        file_id = parse_qs(parsed.query).get("id", [None])[0]
    if not file_id:
        raise RuntimeError("No se pudo identificar el archivo de Google Drive.")
    return f"https://drive.google.com/uc?export=download&id={file_id}"


def filename_from_response(response, fallback):
    header = Message()
    header["content-disposition"] = response.headers.get("Content-Disposition", "")
    return safe_name(header.get_filename() or Path(urlparse(response.url).path).name or fallback)


def stream_to_file(response, folder, fallback):
    content_type = response.headers.get("Content-Type", "").lower()
    if "text/html" in content_type:
        raise RuntimeError("El servicio devolvió una página web en vez del archivo. Puede requerir permisos.")
    length = response.headers.get("Content-Length")
    if length and length.isdigit() and int(length) > MAX_DOWNLOAD_BYTES:
        raise RuntimeError(f"El archivo supera el límite de {MAX_FILE_SIZE_MB} MB.")
    target_name = filename_from_response(response, fallback)
    if not Path(target_name).suffix:
        guessed = mimetypes.guess_extension(content_type.split(";", 1)[0].strip())
        if guessed:
            target_name += guessed
    target = Path(folder) / target_name
    total = 0
    with target.open("wb") as output:
        for chunk in response.iter_content(chunk_size=1024 * 1024):
            if not chunk:
                continue
            total += len(chunk)
            if total > MAX_DOWNLOAD_BYTES:
                output.close()
                target.unlink(missing_ok=True)
                raise RuntimeError(f"El archivo supera el límite de {MAX_FILE_SIZE_MB} MB.")
            output.write(chunk)
    if total == 0:
        target.unlink(missing_ok=True)
        raise RuntimeError("El servidor devolvió un archivo vacío.")
    return target


def is_okru_url(url):
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower().rstrip(".")
    return host in {"ok.ru", "www.ok.ru", "m.ok.ru", "odnoklassniki.ru", "www.odnoklassniki.ru"} and (
        parsed.path.startswith("/video/") or parsed.path.startswith("/videoembed/")
    )


def download_okru_url(url, folder, quality="best"):
    if not is_okru_url(url):
        raise RuntimeError("Envía un enlace público de vídeo de OK.ru.")
    validate_public_url(url)
    try:
        import yt_dlp
    except ImportError as exc:
        raise RuntimeError("Falta el módulo de descarga de OK.ru en el servidor.") from exc

    output_template = str(Path(folder) / "okru_%(id)s.%(ext)s")
    options = {
        "format": (f"bestvideo[height<={int(quality[:-1])}]+bestaudio/best[height<={int(quality[:-1])}]/best" if quality.endswith("p") and quality[:-1].isdigit() else "best[ext=mp4]/best"),
        "outtmpl": output_template,
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "retries": 2,
        "fragment_retries": 2,
        "socket_timeout": 30,
        "max_filesize": MAX_DOWNLOAD_BYTES,
        "merge_output_format": "mp4",
        "overwrites": True,
    }
    try:
        with yt_dlp.YoutubeDL(options) as downloader:
            info = downloader.extract_info(url, download=True)
            candidates = []
            if isinstance(info, dict):
                if info.get("filepath"):
                    candidates.append(Path(info["filepath"]))
                if info.get("_filename"):
                    candidates.append(Path(info["_filename"]))
                for item in info.get("requested_downloads") or []:
                    if item.get("filepath"):
                        candidates.append(Path(item["filepath"]))
                try:
                    candidates.append(Path(downloader.prepare_filename(info)))
                except Exception:
                    pass
            candidates.extend(Path(folder).glob("okru_*"))
            result = next((item for item in candidates if item.is_file()), None)
            if result is None:
                raise RuntimeError("OK.ru no entregó un archivo de vídeo descargable.")
            if result.stat().st_size > MAX_DOWNLOAD_BYTES:
                result.unlink(missing_ok=True)
                raise RuntimeError(f"El vídeo supera el límite de {MAX_FILE_SIZE_MB} MB.")
            return result
    except RuntimeError:
        raise
    except Exception as exc:
        log.exception("Falló la extracción de OK.ru")
        raise RuntimeError("No se pudo descargar ese vídeo de OK.ru. Comprueba que sea público y que no requiera iniciar sesión o una región permitida.") from exc


def is_mega_url(url):
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower().rstrip(".")
    return host == "mega.nz" or host.endswith(".mega.nz") or host == "mega.co.nz" or host.endswith(".mega.co.nz")


def download_mega_url(url, folder):
    """Download a public MEGA file or folder without requiring user credentials."""
    if not is_mega_url(url):
        raise RuntimeError("Envía un enlace público válido de MEGA.nz.")

    async def download():
        try:
            from mega.client import MegaNzClient
        except ImportError as exc:
            raise RuntimeError("Falta la biblioteca de descarga de MEGA en el servidor.") from exc

        async with MegaNzClient() as mega:
            # MEGA's public-link API requires a client session; an anonymous
            # temporary account avoids storing or requesting user credentials.
            await mega.login()
            info = mega.parse_url(url)
            if info.is_folder:
                filesystem = await mega.get_public_filesystem(info.public_handle, info.public_key)
                nodes = list(filesystem.files_from(info.selected_node))
                if not nodes:
                    raise RuntimeError("La carpeta pública de MEGA está vacía o no contiene archivos.")
                if len(nodes) > 100:
                    raise RuntimeError("La carpeta contiene más de 100 archivos; divídela en carpetas más pequeñas.")
                total_size = sum(int(node.size or 0) for node in nodes)
                if total_size > MAX_DOWNLOAD_BYTES:
                    raise RuntimeError(f"La carpeta supera el límite de descarga de {MAX_FILE_SIZE_MB} MB.")
            else:
                file_info = await mega.get_public_file_info(info.public_handle, info.public_key)
                if int(file_info.size) > MAX_DOWNLOAD_BYTES:
                    raise RuntimeError(f"El archivo supera el límite de descarga de {MAX_FILE_SIZE_MB} MB.")

            results = await mega.download_url(url, folder)
            if results.fails:
                first_error = next(iter(results.fails.values()))
                raise RuntimeError(f"MEGA no pudo descargar uno o más archivos: {first_error}")
            paths = [Path(path) for path in results.success.values()]
            if not paths:                raise RuntimeError("MEGA no devolvió ningún archivo descargado.")

            if not info.is_folder or len(paths) == 1:
                return paths[0]

            archive_path = Path(folder) / "mega_folder_download.zip"
            with zipfile.ZipFile(archive_path, "w", compression=zipfile.ZIP_STORED) as archive:
                for path in paths:
                    archive.write(path, arcname=path.relative_to(folder))
            return archive_path

    try:
        return asyncio.run(download())
    except RuntimeError:
        raise
    except Exception as exc:
        log.exception("Falló la descarga desde MEGA")
        raise RuntimeError("No se pudo descargar el enlace de MEGA. Comprueba que sea público, válido y que no requiera contraseña o acceso privado.") from exc




def is_torrent_url(url):
    return url.lower().startswith("magnet:?") or (
        url.lower().startswith(("http://", "https://"))
        and urlparse(url).path.lower().endswith(".torrent")
    )


def _download_torrent(url, folder, progress_callback=None):
    from torrentp import TorrentDownloader
    source = url
    if url.lower().startswith(("http://", "https://")):
        validate_public_url(url)
        with requests.get(url, headers={"User-Agent": USER_AGENT}, stream=True,
                          allow_redirects=True, timeout=(30, 90)) as response:
            response.raise_for_status()
            validate_public_url(response.url)
            torrent_file = stream_to_file(response, folder, "download.torrent")
            if torrent_file.suffix.lower() != ".torrent":
                torrent_file = torrent_file.with_suffix(".torrent")
            source = str(torrent_file)
    elif not url.lower().startswith("magnet:?"):
        raise RuntimeError("Envía un enlace magnet, un hash de 40 caracteres o un archivo .torrent público.")

    def report_progress(phase, downloaded=0, total=0, peers=0, rate=0, elapsed=None):
        if progress_callback:
            try:
                progress_callback({
                    "phase": phase, "downloaded": downloaded, "total": total,
                    "peers": peers, "rate": rate,
                    "elapsed": int(elapsed) if elapsed is not None else 0,
                })
            except Exception:
                log.exception("No se pudo actualizar el progreso del torrent")

    async def run_download():
        # Keep TorrentP's low-memory profile for Render's limited RAM, but
        # monitor metadata, peer availability and payload progress explicitly.
        downloader = TorrentDownloader(source, folder, low_memory=True, stop_after_download=True)
        log_cgroup_memory("inicio del torrent")
        task = asyncio.create_task(downloader.start_download(download_speed=0, upload_speed=0))
        try:
            report_progress("metadata")
            metadata_started = time.monotonic()
            while downloader._downloader is None or downloader._downloader._file is None:
                if task.done():
                    await task
                    raise RuntimeError("El motor torrent terminó antes de crear la conexión. Comprueba el magnet y sus fuentes.")
                elapsed = int(time.monotonic() - metadata_started)
                report_progress("metadata", peers=0, elapsed=elapsed)
                if elapsed > 120:
                    raise RuntimeError("El torrent no pudo obtener sus metadatos en 2 minutos. Comprueba que el magnet sea válido y que sus trackers respondan.")
                await asyncio.sleep(2)

            torrent_handle = downloader._downloader._file
            while not torrent_handle.has_metadata():
                if task.done():
                    await task
                    raise RuntimeError("El motor torrent terminó sin recibir los metadatos.")
                elapsed = int(time.monotonic() - metadata_started)
                peers = 0
                try:
                    peers = int(getattr(torrent_handle.status(), "num_peers", 0) or 0)
                except Exception:
                    pass
                report_progress("metadata", peers=peers, elapsed=elapsed)
                if elapsed > 120:
                    raise RuntimeError("Los trackers no entregaron los metadatos del torrent en 2 minutos.")
                await asyncio.sleep(2)

            initial_status = torrent_handle.status()
            wanted = int(getattr(initial_status, "total_wanted", 0) or 0)
            if wanted > MAX_DOWNLOAD_BYTES:
                raise RuntimeError(f"El torrent supera el límite de {MAX_FILE_SIZE_MB} MB.")

            log.info(
                "Torrent metadata ready: size=%s bytes, peers=%s",
                wanted,
                int(getattr(initial_status, "num_peers", 0) or 0),
            )
            report_progress(
                "downloading", int(getattr(initial_status, "total_wanted_done", 0) or 0),
                wanted, int(getattr(initial_status, "num_peers", 0) or 0),
                int(getattr(initial_status, "download_rate", 0) or 0),
            )
            download_started = time.monotonic()
            last_progress_at = download_started
            last_log_at = 0
            last_done = -1
            last_reannounce_at = download_started

            while True:
                now = time.monotonic()

                # TorrentP may invalidate libtorrent's handle as its worker exits.
                # Check the task BEFORE touching the handle; verify completion
                # from the files on disk once TorrentP has stopped.
                if task.done():
                    await task
                    disk_bytes = sum(
                        p.stat().st_size for p in Path(folder).rglob("*")
                        if p.is_file() and p.suffix.lower() != ".torrent"
                    )
                    if disk_bytes < wanted:
                        raise RuntimeError(
                            f"El motor torrent se detuvo antes de completar los datos "
                            f"({disk_bytes}/{wanted} bytes; "
                            f"{disk_bytes * 100.0 / wanted:.1f}%)."
                        )
                    break

                current = torrent_handle.status()
                done = int(getattr(current, "total_wanted_done", 0) or 0)
                peers = int(getattr(current, "num_peers", 0) or 0)
                rate = int(getattr(current, "download_rate", 0) or 0)

                if done > last_done:
                    last_done = done
                    last_progress_at = now

                # Recover discovery using only the torrent's existing trackers
                # and DHT; do not inject third-party trackers into the magnet.
                if (peers == 0 or now - last_progress_at >= 60) and now - last_reannounce_at >= 90:
                    try:
                        force_reannounce = getattr(torrent_handle, "force_reannounce", None)
                        if callable(force_reannounce):
                            force_reannounce()
                        force_dht_announce = getattr(torrent_handle, "force_dht_announce", None)
                        if callable(force_dht_announce):
                            force_dht_announce()
                        log.info(
                            "Torrent source discovery refreshed (peers=%s, downloaded=%s/%s)",
                            peers, done, wanted,
                        )
                    except Exception:
                        log.debug("Torrent reannounce was unavailable; keeping existing connections", exc_info=True)
                    last_reannounce_at = now

                report_progress("downloading", done, wanted, peers, rate)

                if now - last_log_at >= 30:
                    log.info(
                        "Torrent progress: %s/%s bytes, peers=%s, download_rate=%s B/s",
                        done, wanted, peers, rate,
                    )
                    last_log_at = now
                    log_cgroup_memory("torrent en ejecución")

                if done >= wanted:
                    break
                if now - download_started > 3600:
                    raise RuntimeError("El torrent superó el límite de espera de 60 minutos.")

                if now - last_progress_at > 600:
                    if peers == 0:
                        raise RuntimeError("No se encontraron fuentes activas durante 10 minutos. El torrent puede no tener seeders disponibles o la red de Render no logra conectarse.")
                    raise RuntimeError("Hay peers conectados, pero no llegan datos desde hace 10 minutos. Prueba con otro magnet o un torrent con más fuentes.")

                await asyncio.sleep(5)

            if not task.done():
                await task
            report_progress("complete", wanted, wanted, 0, 0)
        finally:
            if downloader._session:
                try:
                    downloader.stop_download()
                except Exception:
                    log.debug("TorrentP cleanup: session already stopped", exc_info=True)
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
    try:
        asyncio.run(run_download())
    except RuntimeError:
        raise
    except Exception as exc:
        log.exception("Falló la descarga torrent")
        raise RuntimeError("No se pudo completar el torrent. Comprueba que tenga fuentes activas y que el enlace sea válido.") from exc
    files = [p for p in Path(folder).rglob("*") if p.is_file() and p.suffix.lower() != ".torrent"]
    if not files:        raise RuntimeError("El torrent terminó sin archivos descargados.")
    if len(files) > 100 or sum(p.stat().st_size for p in files) > MAX_DOWNLOAD_BYTES:
        raise RuntimeError("El contenido torrent supera los límites de tamaño o cantidad de archivos.")
    if len(files) == 1:
        return files[0]
    archive_path = Path(folder) / "torrent_download.zip"
    with zipfile.ZipFile(archive_path, "w", compression=zipfile.ZIP_STORED) as archive:
        for item in files:
            archive.write(item, arcname=item.relative_to(folder))
    return archive_path



def download_torrent(url, folder, progress_callback=None):
    """Run one torrent session at a time and never overlap it with FFmpeg."""
    log.info("Esperando turno de descarga torrent")
    with HEAVY_WORK_LOCK:
        log_cgroup_memory("antes de iniciar torrent")
        result = _download_torrent(url, folder, progress_callback)
        log_cgroup_memory("después de completar torrent")
        return result


def is_ext_page_url(url):
    """Recognize EXT catalogue/detail pages, excluding direct .torrent files."""
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower().rstrip(".")
    return host in {"ext.to", "www.ext.to"} and not parsed.path.lower().endswith(".torrent")


def resolve_ext_torrent_url(url):
    """Extract a public magnet or direct .torrent URL from an EXT page.

    Does not log in, solve CAPTCHAs, or bypass anti-bot protections.
    """
    parsed = validate_public_url(url)
    if (parsed.hostname or "").lower().rstrip(".") not in {"ext.to", "www.ext.to"}:
        raise RuntimeError("Solo se pueden procesar páginas públicas de EXT.")

    try:
        response = requests.get(
            url,
            headers={"User-Agent": USER_AGENT, "Accept": "text/html,application/xhtml+xml"},
            timeout=(20, 45),
            allow_redirects=True,
        )
        response.raise_for_status()
    except requests.HTTPError as exc:
        status_code = getattr(getattr(exc, "response", None), "status_code", None)
        if status_code == 403:
            raise RuntimeError(
                "EXT rechazó el acceso desde Render (HTTP 403). No se puede abrir esa ficha automáticamente. "
                "Abre la ficha en tu navegador, pulsa \"View Hash\" y envía al bot: HASH: seguido de los 40 caracteres hexadecimales. También puedes enviar el magnet o el .torrent directamente."
            ) from exc
        if status_code == 429:
            raise RuntimeError(
                "EXT está limitando temporalmente las solicitudes (HTTP 429). "
                "Abre la ficha en tu navegador y envía el magnet o el .torrent directamente."
            ) from exc
        raise RuntimeError(
            f"EXT no permitió abrir la página (HTTP {status_code or 'desconocido'}). "
            "Envía el magnet o el .torrent directamente."
        ) from exc
    except requests.RequestException as exc:
        raise RuntimeError(
            "No se pudo conectar con EXT desde Render. Abre la ficha en tu navegador y envía el magnet o el .torrent directamente."
        ) from exc

    final = urlparse(response.url)
    if (final.hostname or "").lower().rstrip(".") not in {"ext.to", "www.ext.to"}:
        raise RuntimeError("EXT redirigió a un dominio inesperado.")
    if "text/html" not in response.headers.get("Content-Type", "").lower():
        raise RuntimeError("EXT no devolvió una página HTML.")

    from bs4 import BeautifulSoup
    soup = BeautifulSoup(response.text, "html.parser")

    # Prefer explicit magnet/torrent links in anchors and data attributes.
    for element in soup.find_all(True):
        values = []
        if element.name == "a":
            values.append(element.get("href", ""))
        for attr in ("data-magnet", "data-href", "data-url", "data-download"):
            values.append(element.get(attr, ""))
        for raw in values:
            candidate = html.unescape(str(raw or "").strip())
            if candidate.lower().startswith("magnet:?"):
                return candidate
            if candidate:
                absolute = urljoin(response.url, candidate)
                target = urlparse(absolute)
                if target.scheme in {"http", "https"} and target.path.lower().endswith(".torrent"):
                    validate_public_url(absolute)
                    return absolute

    # Some pages embed these links in JSON or script text.
    page_text = html.unescape(response.text)
    magnet_match = re.search(r"magnet:\?[^\s\"'<>]+", page_text, re.IGNORECASE)
    if magnet_match:
        return magnet_match.group(0).rstrip(",;)")
    torrent_match = re.search(r"https?://[^\s\"'<>]+?\.torrent(?:\?[^\s\"'<>]*)?", page_text, re.IGNORECASE)
    if torrent_match:
        direct = torrent_match.group(0).rstrip(",;)")
        validate_public_url(direct)
        return direct

    raise RuntimeError(
        "Abrí la ficha de EXT, pero no encontré un enlace magnet ni un archivo .torrent público. "
        "Si EXT exige verificación o bloquea el acceso automático, el bot no intentará saltarse esa protección."
    )

def download_url(url, folder):
    validate_public_url(url)
    host = (urlparse(url).hostname or "").lower()
    fallback = "download.bin"

    if host in {"mediafire.com", "www.mediafire.com"}:
        # Page-style links must be resolved to the download button.
        url = mediafire_direct_url(url)
        fallback = "mediafire_download.bin"
    elif is_mediafire_host(host):
        # Direct CDN links such as download1530.mediafire.com are already
        # download URLs; do not parse them as MediaFire HTML pages.
        fallback = Path(urlparse(url).path).name or "mediafire_download.bin"
    elif host in {"drive.google.com", "docs.google.com"}:
        url = google_drive_url(url)
        fallback = "google_drive_download.bin"

    validate_public_url(url)
    with requests.get(
        url, headers={"User-Agent": USER_AGENT}, stream=True,
        allow_redirects=True, timeout=(30, 90),
    ) as response:
        response.raise_for_status()
        validate_public_url(response.url)
        # Google Drive can return a confirmation page for larger files.
        if "text/html" in response.headers.get("Content-Type", "").lower() and "drive.google.com" in response.url:
            token = next(
                (value for key, value in response.cookies.items() if key.startswith("download_warning")),
                None,
            )
            if not token:
                from bs4 import BeautifulSoup
                soup = BeautifulSoup(response.text, "html.parser")
                field = soup.find("input", {"name": "confirm"})
                token = field.get("value") if field else None
            if token:
                confirm_url = response.url + ("&" if "?" in response.url else "?") + f"confirm={token}"
                response.close()
                with requests.get(
                    confirm_url, headers={"User-Agent": USER_AGENT}, stream=True,
                    allow_redirects=True, timeout=(30, 90),                ) as confirmed:
                    confirmed.raise_for_status()
                    validate_public_url(confirmed.url)
                    return stream_to_file(confirmed, folder, fallback)
        return stream_to_file(response, folder, fallback)


def _safe_archive_target(root, member_name):
    # Reject absolute paths and traversal attempts before writing anything.
    normalized = member_name.replace("\\\\", "/")
    if normalized.startswith("/") or re.match(r"^[A-Za-z]:", normalized):
        raise RuntimeError("El comprimido contiene una ruta no permitida.")
    target = (root / normalized).resolve()
    base = root.resolve()
    if target != base and base not in target.parents:
        raise RuntimeError("El comprimido intenta escribir fuera de su carpeta.")
    return target


def extract_archive(archive_path, destination):
    """Extract ZIP/RAR safely, with limits against archive bombs."""
    archive_path = Path(archive_path)
    destination = Path(destination)
    destination.mkdir(parents=True, exist_ok=True)
    suffix = archive_path.suffix.lower()
    extracted = []
    total = 0
    max_members = 100

    if suffix == ".zip":
        archive = zipfile.ZipFile(archive_path)
        members = archive.infolist()
        if len(members) > max_members:
            archive.close()
            raise RuntimeError(f"El comprimido contiene más de {max_members} elementos.")
        try:
            for info in members:
                if info.is_dir():
                    continue
                mode = (info.external_attr >> 16) & 0xFFFF
                if stat.S_ISLNK(mode):
                    raise RuntimeError("El ZIP contiene enlaces simbólicos no permitidos.")
                target = _safe_archive_target(destination, info.filename)
                total += info.file_size
                if total > MAX_DOWNLOAD_BYTES:
                    raise RuntimeError("El contenido extraído supera el límite configurado.")
                target.parent.mkdir(parents=True, exist_ok=True)
                written = 0
                with archive.open(info, "r") as source, target.open("wb") as output:
                    while True:
                        chunk = source.read(1024 * 1024)
                        if not chunk:
                            break
                        written += len(chunk)
                        if written > info.file_size or written > MAX_DOWNLOAD_BYTES:
                            raise RuntimeError("Tamaño inesperado dentro del ZIP.")
                        output.write(chunk)
                if written != info.file_size:
                    raise RuntimeError("Un archivo del ZIP está incompleto.")
                extracted.append(target)
        finally:
            archive.close()

    elif suffix == ".rar":
        if not shutil.which("unar"):
            raise RuntimeError(
                "El soporte RAR necesita el programa unar en Render. "
                "Configura el Build Command como: bash .render-build.sh"
            )
        # unar handles modern RAR5 and multi-volume sets (part1/part2 or .r00)
        # when all volumes are present in the same source directory.
        result = subprocess.run(
            ["unar", "-q", "-o", str(destination), str(archive_path)],
            capture_output=True, text=True, timeout=900, check=False,
        )
        if result.returncode != 0:
            details = (result.stderr or result.stdout or "").strip()
            if re.search(r"password|encrypted|passphrase", details, re.IGNORECASE):
                raise RuntimeError("El RAR está protegido con contraseña; envía un archivo sin contraseña.")
            raise RuntimeError(
                "No se pudo extraer el RAR. Comprueba que estén todas las partes "
                "(.part1.rar, .part2.rar, etc.) y que el archivo no esté dañado."
            )
        base = destination.resolve()
        for item in destination.rglob("*"):
            if item.is_symlink():
                raise RuntimeError("El RAR contiene enlaces simbólicos no permitidos.")
            if not item.is_file():
                continue
            resolved = item.resolve()
            if resolved != base and base not in resolved.parents:
                raise RuntimeError("El RAR contiene una ruta de extracción no permitida.")
            total += item.stat().st_size
            if total > MAX_DOWNLOAD_BYTES:
                raise RuntimeError("El contenido extraído supera el límite configurado.")
            extracted.append(item)
            if len(extracted) > max_members:
                raise RuntimeError(f"El comprimido contiene más de {max_members} elementos.")
    else:
        return []

    if not extracted:
        raise RuntimeError("El comprimido no contiene archivos para enviar.")
    return extracted


def extract_archives_recursively(files, destination, depth=0):
    """Extract nested ZIP/RAR files, including RARs inside torrent bundles."""
    pending = [(Path(item), depth) for item in files]
    output = []
    archive_number = 0
    while pending:
        item, level = pending.pop(0)
        if not item.is_file():
            continue
        name = item.name.lower()
        # A multipart RAR set is extracted once, starting from part1.
        if re.search(r"\.part\d+\.rar$", name) and not re.search(r"\.part1\.rar$", name):
            continue
        if re.search(r"\.r\d{2}$", name):
            continue
        is_rar_part_one = bool(re.search(r"\.part1\.rar$", name))
        if item.suffix.lower() not in {".zip", ".rar"} and not is_rar_part_one:
            output.append(item)
            continue
        if level >= 3:
            raise RuntimeError("Los comprimidos están anidados a demasiados niveles.")
        target_dir = Path(destination) / f"nested_{level}_{archive_number}"
        archive_number += 1
        children = extract_archive(item, target_dir)
        pending.extend((child, level + 1) for child in children)
    return output


async def deny(message):
    user = message.from_user
    if not is_authorized(user.id if user else None):
        await message.reply_text("Este bot es privado. Tu ID no está autorizado.")
        return True
    return False


async def start_handler(client, message):
    config = load_welcome_config()
    welcome_text = (config.get("text") or
                    "¡Hola! Bienvenido/a. Envíame un enlace público para descargarlo.")
    user = message.from_user
    if user:
        # {username} is replaced in custom/default welcome text. If the
        # Telegram account has no public username, use the profile name.
        username = f"@{user.username}" if user.username else (user.first_name or "usuario")
        welcome_text = welcome_text.replace("{username}", username)
    media_id = config.get("file_id")
    media_type = config.get("type")
    if media_id and media_type == "photo":
        await client.send_photo(message.chat.id, media_id, caption=welcome_text[:1024])
    elif media_id and media_type == "animation":
        await client.send_animation(message.chat.id, media_id, caption=welcome_text[:1024])
    else:
        await message.reply_text(welcome_text)


async def set_welcome_handler(client, message):
    if not is_owner(message.from_user.id if message.from_user else None):
        await message.reply_text("Solo el propietario puede configurar la bienvenida.")
        return
    source = message.reply_to_message or message
    media_type = None
    media_id = None
    if source.photo:
        media_type, media_id = "photo", source.photo.file_id
    elif source.animation:
        media_type, media_id = "animation", source.animation.file_id
    if not media_id:
        await message.reply_text(
            "Para configurar la bienvenida, responde a una foto o GIF con /setwelcome "
            "y, si quieres, añade el texto después del comando."
        )
        return
    command_text = message.text or message.caption or ""
    parts = command_text.split(maxsplit=1)
    welcome_text = parts[1].strip() if len(parts) > 1 else (source.caption or "¡Hola! Bienvenido/a.")
    save_welcome_config({"type": media_type, "file_id": media_id, "text": welcome_text})
    await message.reply_text("Bienvenida guardada. Los usuarios la verán al usar /start.")


async def clear_welcome_handler(client, message):
    if not is_owner(message.from_user.id if message.from_user else None):
        await message.reply_text("Solo el propietario puede cambiar la bienvenida.")
        return
    save_welcome_config({})
    await message.reply_text("Bienvenida personalizada eliminada. Se mostrará el saludo predeterminado.")


async def id_handler(client, message):
    if message.from_user:
        await message.reply_text(f"Tu ID de Telegram es: {message.from_user.id}")


async def help_handler(client, message):
    if await deny(message):
        return
    await message.reply_text(
        "Servicios: MEGA, OK.ru, MediaFire, Google Drive, enlaces directos y torrents.\n"
        f"Límite de descarga: {MAX_FILE_SIZE_MB} MB (4 GB por defecto).\n"
        "Para OK.ru añade la calidad al mensaje: 480p, 720p o 1080p.\n"
        "Los torrents requieren fuentes activas; descarga solo contenido que tengas derecho a obtener.\n"
        "EXT: si la página devuelve 403, abre View Hash y envía HASH: seguido de los 40 caracteres.\n"
        "Los enlaces web deben ser públicos y no requerir inicio de sesión, contraseña ni CAPTCHA."
    )


async def link_handler(client, message):
    if await deny(message):
        return
    text = message.text or ""
    hash_match = re.search(r"\b(?:hash|infohash)\s*[:=]\s*([a-f0-9]{40})\b", text, re.IGNORECASE)
    match = re.search(r"(?:https?://[^\s<>]+|magnet:\?[^\s<>]+)", text, re.IGNORECASE)
    if hash_match:
        url = f"magnet:?xt=urn:btih:{hash_match.group(1)}"
    elif match:
        url = match.group(0).rstrip(".,);]")
    else:
        await message.reply_text(
            "Envíame un enlace HTTP/HTTPS, magnet, torrent público o el hash de EXT así: HASH: 40_caracteres"
        )
        return

    quality_match = re.search(r"\b(144|240|360|480|720|1080|1440|2160)p\b", text, re.IGNORECASE)
    quality = quality_match.group(1) + "p" if quality_match else "best"
    status = await message.reply_text(
        "📥 <b>Descarga iniciada</b>\n━━━━━━━━━━━━━━━━━━\n🔗 <i>Enlace recibido</i>\n⏳ Preparando el archivo…",
        parse_mode=ParseMode.HTML,
    )
    try:
        await client.send_chat_action(message.chat.id, ChatAction.TYPING)
        with tempfile.TemporaryDirectory(prefix="bot-download-") as folder:
            loop = asyncio.get_running_loop()
            last_status_edit = [0.0]

            def torrent_progress(info):
                now = time.monotonic()
                if now - last_status_edit[0] < 5:
                    return
                last_status_edit[0] = now
                phase = info.get("phase")
                if phase == "metadata":
                    elapsed = int(info.get("elapsed", 0) or 0)
                    peers = int(info.get("peers", 0) or 0)
                    text_out = (
                        "🧲 <b>Buscando metadatos del torrent</b>\n━━━━━━━━━━━━━━━━━━\n"
                        f"🌐 <b>Peers detectados:</b> {peers}\n"
                        f"⏱ <b>Tiempo buscando:</b> {elapsed // 60:02d}:{elapsed % 60:02d}\n"
                        "🔎 Esperando información del torrent…"
                    )
                elif phase == "complete":
                    text_out = (
                        "✅ <b>Descarga torrent completada</b>\n━━━━━━━━━━━━━━━━━━\n"
                        "📦 Preparando archivos y comprobando comprimidos…"                    )
                else:
                    downloaded = int(info.get("downloaded", 0) or 0)
                    total = int(info.get("total", 0) or 0)
                    peers = int(info.get("peers", 0) or 0)
                    rate = int(info.get("rate", 0) or 0)
                    percent = min(100.0, downloaded * 100.0 / total) if total else 0.0
                    def human_size(value):
                        amount = float(value)
                        for unit in ("B", "KB", "MB", "GB", "TB"):
                            if amount < 1024 or unit == "TB":
                                return f"{amount:.1f} {unit}"
                            amount /= 1024
                    text_out = (
                        "🧲 <b>Descargando torrent</b>\n━━━━━━━━━━━━━━━━━━\n"
                        f"📊 <b>Progreso:</b> {percent:.1f}%\n"
                        f"📥 <b>Descargado:</b> {human_size(downloaded)} / {human_size(total)}\n"
                        f"🚀 <b>Velocidad:</b> {human_size(rate)}/s\n"
                        f"🌐 <b>Peers:</b> {peers}\n"
                        "━━━━━━━━━━━━━━━━━━\n⏳ La descarga continúa…"
                    )
                future = asyncio.run_coroutine_threadsafe(
                    safe_edit_text(status, text_out, parse_mode=ParseMode.HTML), loop
                )
                def log_edit_result(done_future):
                    try:
                        done_future.result()
                    except Exception:
                        log.debug("El mensaje de progreso ya no se pudo editar", exc_info=True)
                future.add_done_callback(log_edit_result)

            if is_ext_page_url(url):
                await safe_edit_text(status, 
                    "🔎 <b>Analizando página de EXT</b>\n━━━━━━━━━━━━━━━━━━\n🧲 Buscando enlace magnet o archivo .torrent…",
                    parse_mode=ParseMode.HTML,
                )
                torrent_url = await asyncio.to_thread(resolve_ext_torrent_url, url)
                await safe_edit_text(status, 
                    "🧲 <b>Enlace torrent encontrado</b>\n━━━━━━━━━━━━━━━━━━\n🌐 Conectando con las fuentes…",
                    parse_mode=ParseMode.HTML,
                )
                path = await asyncio.to_thread(download_torrent, torrent_url, folder, torrent_progress)
            elif is_torrent_url(url):
                await safe_edit_text(status, 
                    "🧲 <b>Conectando al torrent</b>\n━━━━━━━━━━━━━━━━━━\n🌐 Buscando fuentes…",
                    parse_mode=ParseMode.HTML,
                )
                path = await asyncio.to_thread(download_torrent, url, folder, torrent_progress)
            elif is_mega_url(url):
                path = await asyncio.to_thread(download_mega_url, url, folder)
            elif is_okru_url(url):
                path = await asyncio.to_thread(download_okru_url, url, folder, quality)
            else:
                path = await asyncio.to_thread(download_url, url, folder)

            if path.suffix.lower() in {".zip", ".rar"}:
                extract_dir = Path(folder) / "extracted"
                await safe_edit_text(status, 
                    f"✅ <b>Descarga completada</b>\n📦 <code>{html.escape(path.name)}</code>\n\n🗂 Extrayendo archivos…",
                    parse_mode=ParseMode.HTML,
                )
                files = await asyncio.to_thread(extract_archive, path, extract_dir)
                files = await asyncio.to_thread(
                    extract_archives_recursively, files, Path(folder) / "nested_archives"
                )
                await safe_edit_text(status, 
                    f"✅ <b>Extracción completada</b>\n📁 {len(files)} archivo(s)\n\n📤 Preparando envío a Telegram…",
                    parse_mode=ParseMode.HTML,
                )
            else:
                files = [path]
                await safe_edit_text(status, 
                    f"✅ <b>Descarga completada</b>\n🎬 <code>{html.escape(path.name)}</code>\n"
                    f"💾 <b>Tamaño:</b> {path.stat().st_size / 1024 / 1024:.1f} MB\n\n"
                    "📤 <b>Enviando a Telegram…</b>",
                    parse_mode=ParseMode.HTML,
                )

            # If a torrent delivered a standalone RAR, or an archive was extracted
            # from a bundle, process it before sending the final files.
            if files and any(p.suffix.lower() == ".rar" or p.suffix.lower() == ".zip" for p in files):
                files = await asyncio.to_thread(
                    extract_archives_recursively, files, Path(folder) / "nested_archives"
                )

            last_upload_edit = [0.0]

            upload_state = {
                "last_progress": time.monotonic(), "current": 0, "total": 0,
                "filename": "", "file_index": 0, "file_count": 0,
                "dirty": False,
            }

            def upload_progress(current, total, filename, file_index, file_count):
                # Pyrogram invokes progress callbacks from its upload worker.
                # Keep callbacks synchronous and data-only: never schedule
                # Pyrogram coroutines from this worker thread.
                upload_state.update({
                    "last_progress": time.monotonic(),
                    "current": current,
                    "total": total,
                    "filename": filename,
                    "file_index": file_index,
                    "file_count": file_count,
                    "dirty": True,
                })

            async def send_with_stall_guard(coro):
                upload_state.update({
                    "last_progress": time.monotonic(),
                    "current": 0,
                    "total": 0,
                    "filename": "",
                    "dirty": False,
                })
                task = asyncio.create_task(coro)
                started = time.monotonic()
                last_ui_edit = 0.0
                try:
                    while not task.done():
                        await asyncio.sleep(2)
                        now = time.monotonic()
                        if now - started > 3600:
                            task.cancel()
                            raise RuntimeError("La subida superó el límite de 60 minutos.")
                        if now - upload_state["last_progress"] > 300:
                            task.cancel()
                            raise RuntimeError("La subida a Telegram no avanzó durante 5 minutos. El archivo sigue descargado en el servidor; vuelve a intentarlo.")
                        if upload_state["dirty"] and now - last_ui_edit >= 5:
                            current = int(upload_state["current"] or 0)
                            total = int(upload_state["total"] or 0)
                            filename = html.escape(upload_state["filename"] or "archivo")
                            file_index = upload_state["file_index"]
                            file_count = upload_state["file_count"]
                            percent = min(100.0, current * 100.0 / total) if total else 0.0

                            def human_size(value):
                                amount = float(value)
                                for unit in ("B", "KB", "MB", "GB", "TB"):
                                    if amount < 1024 or unit == "TB":
                                        return f"{amount:.1f} {unit}"
                                    amount /= 1024
                            text_out = (
                                "📤 <b>Enviando a Telegram</b>\n━━━━━━━━━━━━━━━━━━\n"
                                f"📁 <b>Archivo:</b> {file_index}/{file_count}\n"
                                f"🎞 <code>{filename}</code>\n"
                                f"📊 <b>Progreso:</b> {percent:.1f}%\n"
                                f"📤 <b>Enviado:</b> {human_size(current)} / {human_size(total)}"
                            )
                            try:
                                await safe_edit_text(status, text_out, parse_mode=ParseMode.HTML)
                            except Exception:
                                log.debug("No se pudo actualizar el progreso de subida", exc_info=True)
                            upload_state["dirty"] = False
                            last_ui_edit = now
                    return await task
                finally:
                    if not task.done():
                        task.cancel()
                        await asyncio.gather(task, return_exceptions=True)

            for index, file_path in enumerate(files):
                size = file_path.stat().st_size
                caption = message.caption or None if index == 0 else None
                if file_path.suffix.lower() in VIDEO_EXTENSIONS:
                    # Match Universalbot: include the video's filename/title as its caption.
                    video_caption = html.escape(message.caption or file_path.stem)
                    if size > MAX_TELEGRAM_VIDEO_BYTES:
                        raise RuntimeError(f"El vídeo {file_path.name} supera el límite de subida de Telegram (aprox. 2 GB por archivo).")
                    video_metadata = await asyncio.to_thread(
                        get_video_metadata_and_thumbnail, file_path, folder
                    )
                    send_options = {
                        "caption": video_caption,
                        "supports_streaming": True,
                        "progress": upload_progress,
                        "progress_args": (file_path.name, index + 1, len(files)),
                    }
                    if video_metadata["duration"] > 0:
                        send_options["duration"] = video_metadata["duration"]
                    if video_metadata["width"] > 0 and video_metadata["height"] > 0:
                        send_options["width"] = video_metadata["width"]
                        send_options["height"] = video_metadata["height"]
                    if video_metadata["thumb"]:
                        send_options["thumb"] = video_metadata["thumb"]
                    await send_with_stall_guard(client.send_video(
                        message.chat.id, str(file_path), **send_options,
                    ))
                else:
                    await send_with_stall_guard(client.send_document(
                        message.chat.id, str(file_path), caption=caption,
                        progress=upload_progress,
                        progress_args=(file_path.name, index + 1, len(files)),
                    ))
        await status.delete()
    except Exception as exc:
        log.exception("Falló la descarga o el envío")
        detail = str(exc)
        if isinstance(exc, RPCError):
            detail = "Telegram rechazó el archivo o no pudo completar la subida."
        await safe_edit_text(status, f"No se pudo completar la operación: {detail[:700]}")




async def archive_message_handler(client, message):
    """Receive a RAR/ZIP sent as a Telegram document and return extracted files."""
    if await deny(message):
        return
    document = message.document
    if not document:
        return
    filename = safe_name(document.file_name or "archive.bin")
    suffix = Path(filename).suffix.lower()
    if suffix in VIDEO_EXTENSIONS:
        if document.file_size and document.file_size > MAX_DOWNLOAD_BYTES:
            await message.reply_text(f"El vídeo supera el límite de {MAX_FILE_SIZE_MB} MB.")
            return
        status = await message.reply_text(
            "🎬 <b>Vídeo recibido como documento</b>\n━━━━━━━━━━━━━━━━━━\n⬇️ Preparando descarga…",
            parse_mode=ParseMode.HTML,
        )
        try:
            with tempfile.TemporaryDirectory(prefix="bot-document-video-") as folder:
                original_path = Path(folder) / filename
                download_state = {"current": 0, "total": int(document.file_size or 0)}
                last_download_edit = [0.0]

                def document_download_progress(current, total, *_):
                    download_state["current"] = int(current or 0)
                    download_state["total"] = int(total or download_state["total"] or 0)

                download_task = asyncio.create_task(
                    client.download_media(
                        message, file_name=str(original_path),
                        progress=document_download_progress,
                    )
                )
                download_started = time.monotonic()
                while not download_task.done():
                    await asyncio.sleep(2)
                    now = time.monotonic()
                    if now - download_started > 1800:
                        download_task.cancel()
                        raise RuntimeError("La descarga del vídeo superó el límite de 30 minutos.")
                    if now - last_download_edit[0] >= 5:
                        current = download_state["current"]
                        total = download_state["total"]
                        percent = min(100.0, current * 100.0 / total) if total else 0.0
                        await safe_edit_text(status, 
                            "⬇️ <b>Descargando vídeo desde Telegram</b>\n━━━━━━━━━━━━━━━━━━\n"
                            f"📊 <b>Progreso:</b> {percent:.1f}%\n"
                            f"📥 <b>Descargado:</b> {current / 1024 / 1024:.1f} / {total / 1024 / 1024:.1f} MB",
                            parse_mode=ParseMode.HTML,
                        )
                        last_download_edit[0] = now
                downloaded = await download_task
                if not downloaded or not original_path.is_file():
                    raise RuntimeError("Telegram no entregó el vídeo completo.")
                video_path = original_path
                if suffix != ".mp4":
                    convert_state = {
                        "phase": "waiting", "percent": 0.0,
                        "elapsed": 0.0, "duration": 0.0,
                    }
                    last_convert_edit = [0.0]
                    conversion_job_id = f"{message.chat.id}:{message.id}"
                    conversion_started = time.monotonic()

                    def conversion_started_callback():
                        convert_state["phase"] = "converting"
                        log.info(
                            "Conversión %s: progreso de FFmpeg iniciado",
                            conversion_job_id,
                        )

                    last_memory_log = [0.0]

                    def conversion_progress(percent, elapsed, duration):
                        convert_state.update({
                            "percent": float(percent or 0),
                            "elapsed": float(elapsed or 0),
                            "duration": float(duration or 0),
                        })
                        now = time.monotonic()
                        if now - last_memory_log[0] >= 15:
                            log_cgroup_memory("conversión de vídeo")
                            last_memory_log[0] = now

                    await safe_edit_text(status, 
                        "🎞 <b>Convirtiendo vídeo a MP4</b>\n━━━━━━━━━━━━━━━━━━\n📊 Progreso: 0.0%",
                        parse_mode=ParseMode.HTML,
                    )
                    conversion_task = asyncio.create_task(asyncio.to_thread(
                        convert_video_to_mp4,
                        original_path,
                        folder,
                        conversion_progress,
                        conversion_started_callback,
                        conversion_job_id,
                    ))
                    while not conversion_task.done():
                        await asyncio.sleep(2)
                        now = time.monotonic()
                        if now - last_convert_edit[0] >= 5:
                            state = convert_state
                            elapsed = int(state["elapsed"])
                            duration = int(state["duration"])
                            if state["phase"] == "waiting":
                                waited = int(now - conversion_started)
                                status_text = (
                                    "⏳ <b>Esperando turno de conversión</b>\n━━━━━━━━━━━━━━━━━━\n"
                                    "El servidor está terminando otro trabajo pesado.\n"
                                    f"⏱ <b>Tiempo en espera:</b> {waited // 60:02d}:{waited % 60:02d}"
                                )
                            else:
                                status_text = (
                                    "🎞 <b>Convirtiendo vídeo a MP4</b>\n━━━━━━━━━━━━━━━━━━\n"
                                    f"📊 <b>Progreso:</b> {state['percent']:.1f}%\n"
                                    f"⏱ <b>Tiempo:</b> {elapsed // 60:02d}:{elapsed % 60:02d}"
                                    + (f" / {duration // 60:02d}:{duration % 60:02d}" if duration else "")
                                )
                            await safe_edit_text(
                                status, status_text, parse_mode=ParseMode.HTML,
                            )
                            last_convert_edit[0] = now
                    video_path = await conversion_task
                if video_path.stat().st_size > MAX_TELEGRAM_VIDEO_BYTES:
                    raise RuntimeError("El vídeo supera el límite de subida a Telegram (aprox. 2 GB).")
                metadata = await asyncio.to_thread(
                    get_video_metadata_and_thumbnail, video_path, folder
                )
                send_options = {
                    "caption": html.escape(message.caption or Path(filename).stem),
                    "supports_streaming": True,
                }
                if metadata["duration"] > 0:
                    send_options["duration"] = metadata["duration"]
                if metadata["width"] > 0 and metadata["height"] > 0:
                    send_options["width"] = metadata["width"]
                    send_options["height"] = metadata["height"]
                if metadata["thumb"]:
                    send_options["thumb"] = metadata["thumb"]
                await safe_edit_text(status, "📤 <b>Enviando como vídeo a Telegram…</b>", parse_mode=ParseMode.HTML)
                await asyncio.wait_for(
                    client.send_video(message.chat.id, str(video_path), **send_options),
                    timeout=3600,
                )
            await safe_edit_text(status, "✅ <b>Listo.</b> El documento se envió como vídeo.", parse_mode=ParseMode.HTML)
        except Exception as exc:
            log.exception("Falló la conversión o el envío de un vídeo recibido como documento")
            await safe_edit_text(status, 
                f"❌ No se pudo convertir/enviar como vídeo: {html.escape(str(exc)[:500])}",
                parse_mode=ParseMode.HTML,
            )
        return
    if suffix not in {".rar", ".zip"}:
        await message.reply_text("Envía un vídeo, un archivo .rar o .zip para procesarlo.")
        return
    if document.file_size and document.file_size > MAX_DOWNLOAD_BYTES:
        await message.reply_text(f"El comprimido supera el límite de {MAX_FILE_SIZE_MB} MB.")
        return

    status = await message.reply_text(
        "📥 <b>Archivo recibido</b>\n━━━━━━━━━━━━━━━━━━\n⬇️ Descargando el comprimido…",
        parse_mode=ParseMode.HTML,
    )
    try:
        with tempfile.TemporaryDirectory(prefix="bot-archive-") as folder:
            archive_path = Path(folder) / filename
            downloaded = await asyncio.wait_for(
                client.download_media(message, file_name=str(archive_path)),
                timeout=900,
            )
            if not downloaded or not archive_path.is_file():
                raise RuntimeError("Telegram no entregó el archivo completo.")
            await safe_edit_text(status, 
                "🗂 <b>Extrayendo archivo</b>\n━━━━━━━━━━━━━━━━━━\n"
                f"📦 <code>{html.escape(filename)}</code>",
                parse_mode=ParseMode.HTML,
            )
            extracted = await asyncio.wait_for(
                asyncio.to_thread(extract_archive, archive_path, Path(folder) / "extracted"),
                timeout=900,
            )
            extracted = await asyncio.to_thread(
                extract_archives_recursively, extracted, Path(folder) / "nested"
            )
            if not extracted:
                raise RuntimeError("El comprimido no contiene archivos para devolver.")
            await safe_edit_text(status, 
                f"✅ <b>Extracción completada</b>\n📁 {len(extracted)} archivo(s)\n"
                "📤 Enviando los archivos…",
                parse_mode=ParseMode.HTML,
            )
            for index, item in enumerate(extracted):
                caption = f"📁 Extraído: {item.name}" if index == 0 else None
                if item.suffix.lower() in VIDEO_EXTENSIONS and item.stat().st_size <= MAX_TELEGRAM_VIDEO_BYTES:
                    await asyncio.wait_for(
                        client.send_video(message.chat.id, str(item), caption=caption, supports_streaming=True),
                        timeout=3600,
                    )
                else:
                    await asyncio.wait_for(
                        client.send_document(message.chat.id, str(item), caption=caption),
                        timeout=3600,
                    )
        await safe_edit_text(status, "✅ <b>Listo.</b> Archivos extraídos y enviados.", parse_mode=ParseMode.HTML)
    except Exception as exc:
        log.exception("Falló la extracción de un archivo enviado por Telegram")
        await safe_edit_text(status, f"❌ No se pudo extraer el archivo: {html.escape(str(exc)[:600])}", parse_mode=ParseMode.HTML)


async def keep_service_awake():
    """Periodically request the public health endpoint to reduce Render Free idle spin-down."""
    url = os.getenv("KEEPALIVE_URL", "https://bot-download-336z.onrender.com/").strip()
    interval = max(300, int(os.getenv("KEEPALIVE_INTERVAL_SECONDS", "600")))
    timeout = ClientTimeout(total=30)
    await asyncio.sleep(60)
    async with ClientSession(timeout=timeout) as session:
        while True:
            try:
                async with session.get(url, allow_redirects=True) as response:
                    log.info("Keep-alive request to %s returned HTTP %s", url, response.status)
            except Exception:
                log.exception("Keep-alive request failed")
            await asyncio.sleep(interval)

async def health(request):
    return web.Response(text="Bot Download Pyrogram activo")


async def run():
    if not BOT_TOKEN or not API_ID or not API_HASH:
        raise RuntimeError("Configura BOT_TOKEN, API_ID y API_HASH en las variables de entorno.")
    if not ALLOWED_USERS:
        raise RuntimeError("ALLOWED_USERS está vacío. Añade al menos un ID autorizado.")

    bot = Client(
        "bot-download-session",
        api_id=API_ID,
        api_hash=API_HASH,
        bot_token=BOT_TOKEN,
        workers=4,
        max_concurrent_transmissions=6,
    )
    bot.add_handler(MessageHandler(start_handler, filters.private & filters.command("start")))
    bot.add_handler(MessageHandler(set_welcome_handler, filters.private & filters.command("setwelcome")))
    bot.add_handler(MessageHandler(clear_welcome_handler, filters.private & filters.command("clearwelcome")))
    bot.add_handler(MessageHandler(id_handler, filters.private & filters.command("id")))
    bot.add_handler(MessageHandler(help_handler, filters.private & filters.command(["help", "ayuda"])))
    bot.add_handler(MessageHandler(archive_message_handler, filters.private & filters.document))
    # Pyrogram's filters.command is a factory and requires a command list.
    # Exclude known bot commands so only ordinary text reaches the link handler.
    bot.add_handler(
        MessageHandler(
            link_handler,
            filters.private & filters.text & ~filters.command(["start", "id", "help", "ayuda", "setwelcome", "clearwelcome"]),
        )
    )

    web_app = web.Application()
    web_app.router.add_get("/", health)
    runner = web.AppRunner(web_app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", PORT)
    # Telegram may temporarily rate-limit bot authorization (ImportBotAuthorization).
    # Keep the Render process alive and retry only after Telegram's requested wait.
    while True:
        try:
            await bot.start()
            break
        except FloodWait as exc:
            wait_seconds = max(int(getattr(exc, "value", 1)), 1) + 5
            log.warning(
                "Telegram aplicó FLOOD_WAIT durante el inicio. "
                "Se volverá a intentar en %s segundos; no reinicies el servicio.",
                wait_seconds,
            )
            try:
                if bot.is_connected:
                    await bot.stop()
            except Exception:
                log.exception("No se pudo cerrar limpiamente la conexión tras FLOOD_WAIT")
            await asyncio.sleep(wait_seconds)
    await site.start()
    log.info("Bot Pyrogram iniciado; comprobación web en el puerto %s", PORT)
    keepalive_task = asyncio.create_task(keep_service_awake())
    try:
        await asyncio.Event().wait()
    finally:
        keepalive_task.cancel()
        await asyncio.gather(keepalive_task, return_exceptions=True)
        await runner.cleanup()
        await bot.stop()


if __name__ == "__main__":
    asyncio.run(run())