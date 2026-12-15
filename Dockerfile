FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    DISPLAY=:99 \
    CANVA_BROWSER_ENGINE="chromium" \
    CANVA_BROWSER_CHANNEL="chrome" \
    PLAYWRIGHT_BROWSERS_PATH=/ms-playwright

RUN apt-get update && apt-get install -y --no-install-recommends \
    xvfb \
    xauth \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt gunicorn==23.0.0 \
    && playwright install chrome --with-deps

COPY . .
RUN chmod +x /app/docker-entrypoint.sh

EXPOSE 10000
ENTRYPOINT ["/app/docker-entrypoint.sh"]
