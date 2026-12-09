FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt \
    && groupadd --system --gid 10001 voltigo \
    && useradd --system --uid 10001 --gid 10001 --home-dir /app voltigo
COPY app.py catalog.py xml_catalog.py saleplan.py autolister.py orders.py inventory.py autopublish.py homescreen_orders.py pricing.py monitoring.py ./
RUN mkdir -p /data && chown -R voltigo:voltigo /data
USER voltigo
EXPOSE 8080
HEALTHCHECK --interval=30s --timeout=10s --start-period=30s --retries=3 CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/health',timeout=6)"
CMD ["waitress-serve", "--host=0.0.0.0", "--port=8080", "app:app"]
