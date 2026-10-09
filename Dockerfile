# Hosted payrecon (roadmap 6.1). Build context: the repo root.
FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PORT=8000
WORKDIR /app
COPY pyproject.toml README.md ./
COPY payrecon ./payrecon
RUN pip install --no-cache-dir ".[hosted]"
EXPOSE 8000
# proxy headers: Render terminates TLS in front of the container
CMD ["sh", "-c", "uvicorn payrecon.hosted.entry:app --host 0.0.0.0 --port ${PORT} --proxy-headers --forwarded-allow-ips='*'"]
