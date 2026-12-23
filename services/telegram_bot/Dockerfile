FROM python:3.12-slim-bookworm

RUN apt-get update && apt-get install -y --no-install-recommends \
    ffmpeg fonts-inter fonts-noto-core libraqm0 libthai0 tzdata \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 TAIKA_DB_PATH=/data/taika.db
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY taika_bot/ taika_bot/

CMD ["python", "-m", "taika_bot"]
