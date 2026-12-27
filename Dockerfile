# The interactive cards AI apps show (MCP Apps): one self-contained page, mcp_server/ui/dist/app.html.
FROM node:22-slim AS cards
WORKDIR /ui
COPY mcp_server/ui/package.json mcp_server/ui/package-lock.json ./
RUN npm ci --no-audit --no-fund
COPY mcp_server/ui/ ./
RUN npm run build

FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    FLASK_APP=wsgi.py \
    DATA_DIR=/data \
    PORT=5000 \
    WORKER_CHECK_ENABLED=true

RUN apt-get update && apt-get install -y --no-install-recommends curl tesseract-ocr tesseract-ocr-eng \
    tesseract-ocr-jpn tesseract-ocr-chi-sim tesseract-ocr-chi-tra && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .
COPY --from=cards /ui/dist/app.html mcp_server/ui/dist/app.html
RUN chmod +x entrypoint.sh && mkdir -p /data/uploads

VOLUME ["/data"]
EXPOSE 5000 8001 8002

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
  CMD curl -fsS "http://127.0.0.1:${PORT}/api/health" || exit 1

ENTRYPOINT ["./entrypoint.sh"]
