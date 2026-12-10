# PC Parts Inventory sync server - tiny image, Python standard library only.
FROM python:3.13-alpine

ENV PYTHONUNBUFFERED=1 \
    DATA_DIR=/data \
    PORT=8765 \
    SYNC_TOKEN=""

WORKDIR /app
COPY sync_server.py scan_unraid.sh ./
RUN mkdir -p /data

VOLUME /data
EXPOSE 8765

HEALTHCHECK --interval=30s --timeout=5s --start-period=5s \
  CMD python -c "import os,urllib.request; urllib.request.urlopen(f'http://127.0.0.1:{os.environ.get(\"PORT\",\"8765\")}/api/health', timeout=4)"

CMD ["python", "sync_server.py"]
