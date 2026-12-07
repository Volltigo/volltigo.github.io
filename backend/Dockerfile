FROM python:3.12-slim
WORKDIR /app
COPY sync.py /app/sync.py
COPY worker.py /app/worker.py
ENV PYTHONUNBUFFERED=1 VOLTIGO_DB=/data/voltigo.sqlite3
RUN groupadd -g 10001 voltigo && useradd -u 10001 -g voltigo voltigo && mkdir /data && chown voltigo:voltigo /data
USER voltigo
CMD ["python", "/app/worker.py"]
