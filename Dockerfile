FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app

COPY requirements-render.txt .
RUN pip install --no-cache-dir -r requirements-render.txt

COPY . .
RUN sed -i 's/\r$//' /app/start_render.sh && chmod +x /app/start_render.sh

EXPOSE 10000
CMD ["/app/start_render.sh"]
