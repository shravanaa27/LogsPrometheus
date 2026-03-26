# Lightweight dummy metrics exporter for Prometheus
FROM python:3.12-slim

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app.py .

ENV METRICS_HOST=0.0.0.0
ENV METRICS_PORT=8000

EXPOSE 8000

USER nobody

CMD ["python", "-u", "app.py"]
