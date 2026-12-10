FROM python:3.12-slim

ARG TARGETARCH
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates curl fonts-dejavu-core \
    && rm -rf /var/lib/apt/lists/*

# cloudflared — для бесплатного HTTPS-туннеля Mini App.
# Release v1.0 (N3): фиксированная версия, файл проверяется по SHA-256 из заметок к релизу
# (github.com/cloudflare/cloudflared/releases/tag/2026.10.7); не «latest». Новая версия — заменить
# эти четыре строки (версия и суммы трёх файлов linux-amd64, linux-arm64, linux-arm).
ARG CLOUDFLARED_VERSION=2026.10.7
ARG CLOUDFLARED_SHA256_AMD64=1f99fb518b83dec2ba8d870a7cc991d82a77e6196295a3d2754ba17ab9f91872
ARG CLOUDFLARED_SHA256_ARM64=3df43aedc9ff291d1735b5cb576cb97e0b157488796db2e32b28aecabb445775
ARG CLOUDFLARED_SHA256_ARM=74f690f6707182839b63e0465726c7776dd63f0a174390b911d5d71f35cab94e
RUN ARCH="${TARGETARCH:-amd64}" \
    && case "$ARCH" in \
         amd64) SUM="$CLOUDFLARED_SHA256_AMD64" ;; \
         arm64) SUM="$CLOUDFLARED_SHA256_ARM64" ;; \
         arm) SUM="$CLOUDFLARED_SHA256_ARM" ;; \
         *) echo "cloudflared: нет проверенной сборки для $ARCH" >&2; exit 1 ;; \
       esac \
    && curl -fsSL -o /tmp/cloudflared \
       "https://github.com/cloudflare/cloudflared/releases/download/${CLOUDFLARED_VERSION}/cloudflared-linux-${ARCH}" \
    && echo "$SUM  /tmp/cloudflared" | sha256sum -c - \
    && install -m 0755 /tmp/cloudflared /usr/local/bin/cloudflared \
    && rm /tmp/cloudflared

COPY requirements.txt .
RUN pip install -r requirements.txt

COPY release_update.py .
COPY bot ./bot
COPY webapp ./webapp
COPY major.json .

# 1.4.0 fix 4: память для бесплатного тарифа (512 МБ). Glibc держит меньше свободной памяти:
# в нагрузочном тесте 320–395 → 195–240 МБ при той же скорости. Бот ставит то же самое сам
# (bot/perf.py), здесь значения действуют с самого запуска процесса.
ENV MALLOC_ARENA_MAX=2 \
    MALLOC_MMAP_THRESHOLD_=131072

VOLUME ["/app/data"]
EXPOSE 8080
CMD ["python", "-m", "bot"]
