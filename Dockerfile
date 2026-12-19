FROM python:3.11-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

# Native tools required by the existing downloader:
# - unar: RAR/RAR5 and multipart RAR extraction
# - ffmpeg: video metadata and Telegram thumbnails
RUN apt-get update \
    && apt-get install -y --no-install-recommends unar ffmpeg ca-certificates \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt .
RUN python -m pip install --no-cache-dir --upgrade pip \
    && python -m pip install --no-cache-dir -r requirements.txt

COPY . .

EXPOSE 10000
CMD ["python", "app.py"]
