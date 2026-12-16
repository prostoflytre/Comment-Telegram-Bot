FROM python:3.13-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONUTF8=1 \
    PYTHONIOENCODING=utf-8 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg passwd \
    && rm -rf /var/lib/apt/lists/* \
    && useradd --create-home --user-group --shell /usr/sbin/nologin botuser

WORKDIR /app

COPY requirements.txt .
RUN pip install -r requirements.txt

COPY --chown=botuser:botuser . .

USER botuser

CMD ["python", "bot.py"]
