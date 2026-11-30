FROM python:3.11-slim

# gcc とカーネルヘッダーは evdev のビルド用（Linux 向けの wheel が無い）。
# pulseaudio-utils（pactl・parec）と ALSA の pulse プラグインで、ホストの PulseAudio / PipeWire の
# ソケットにつなぐ。Debian の PortAudio は PulseAudio に直接つながらないので、ALSA の既定を pulse にする
RUN apt-get update && apt-get install -y --no-install-recommends \
        libportaudio2 \
        portaudio19-dev \
        gcc libc6-dev linux-libc-dev \
        pulseaudio-utils libasound2-plugins \
    && rm -rf /var/lib/apt/lists/* \
    && printf 'pcm.!default pulse\nctl.!default pulse\n' > /etc/asound.conf

COPY --from=ghcr.io/astral-sh/uv:latest /uv /usr/local/bin/uv

WORKDIR /app
COPY pyproject.toml ./
COPY src/ src/

RUN uv sync --no-dev

# ホストのユーザーで動かす（--user）ので、HOME と Whisper モデルの置き場は書ける場所を指す
ENV SHADOW_CLERK_DATA_DIR=/data \
    HOME=/tmp \
    HF_HOME=/cache/huggingface

EXPOSE 8765

# uv run は起動のたびに開発用の依存まで揃えに行くので、venv の実行ファイルを直接起動する
ENTRYPOINT ["/app/.venv/bin/clerk-daemon", "--dashboard-host", "0.0.0.0"]
