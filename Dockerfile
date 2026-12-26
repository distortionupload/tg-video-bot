FROM python:3.12-slim

RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg ca-certificates \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY bot ./bot

ENV PYTHONUNBUFFERED=1 \
    DATA_DIR=/app/data

# При каждом старте подтягиваем свежий yt-dlp, затем запускаем бота
CMD ["sh", "-c", "pip install --no-cache-dir -q -U 'yt-dlp[default]' gallery-dl || true; exec python -m bot"]
