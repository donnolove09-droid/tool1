FROM python:3.12-slim

# Deno: yt-dlp cần một JS runtime để tải YouTube
COPY --from=denoland/deno:bin /deno /usr/local/bin/deno

RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg fonts-dejavu-core \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY videobot.py .

CMD ["sh", "-c", "uvicorn videobot:app --host 0.0.0.0 --port ${PORT:-10000}"]
