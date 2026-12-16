FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY supplier_routing.py supplier_catalog.py test_supplier_routing.py test_supplier_catalog.py fourkom.py business_model.py watchdog.py allegro_throttle.py offers_dashboard.py app.py catalog.py saleplan.py autolister.py orders.py inventory.py autopublish.py homescreen_orders.py pricing.py monitoring.py draft_repair.py ./
EXPOSE 8080
CMD ["/bin/sh", "-c", "exec waitress-serve --host=0.0.0.0 --port=${PORT:-8080} app:app"]
