FROM python:3.12-slim

RUN apt-get update && apt-get install -y --no-install-recommends \
    ffmpeg curl git ca-certificates gnupg \
    && rm -rf /var/lib/apt/lists/*

# Node for yt-dlp's JS challenge solver and the bgutil POT server. 22, not 20:
# bgutil requires >= 22 and yt-dlp marks node 20 "unsupported".
RUN curl -fsSL https://deb.nodesource.com/setup_22.x | bash - \
    && apt-get install -y nodejs \
    && rm -rf /var/lib/apt/lists/*

# Build bgutil-ytdlp-pot-provider HTTP server
RUN git clone --depth 1 https://github.com/Brainicism/bgutil-ytdlp-pot-provider.git /root/bgutil \
    && cd /root/bgutil/server \
    && npm ci \
    && npx tsc

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt \
    && pip install --no-cache-dir -U --pre "yt-dlp[default]"

COPY . .

EXPOSE 8000

# Start bgutil HTTP POT server in background, then FastAPI
CMD ["sh", "-c", "(cd /root/bgutil/server && node build/main.js --port 4416) & exec uvicorn main:app --host 0.0.0.0 --port ${PORT:-8000}"]
