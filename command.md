
For prometheus and grafana
docker compose up -d --build

docker compose down

For Logs 

docker run -d --rm \
  -p 8000:8000 -p 8001:8001 \
  -e PROMETHEUS_BASE_URL=http://host.docker.internal:9090/api/v1/query_range \
  logs-prometheus-stack:latest \
  tail -f /dev/null



docker build -t logs-prometheus-stack:latest .
docker run --rm -p 8000:8000 -p 8001:8001 \
  -e PROMETHEUS_BASE_URL=http://host.docker.internal:9090/api/v1/query_range \
  logs-prometheus-stack:latest
