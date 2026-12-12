FROM python:3.13-alpine
# docker CLI + compose plugin talk to the socket proxy via DOCKER_HOST.
RUN apk add --no-cache docker-cli docker-cli-compose
WORKDIR /app
COPY pyproject.toml ./
COPY homebase ./homebase
RUN pip install --no-cache-dir .
EXPOSE 8080
HEALTHCHECK --interval=30s --timeout=5s --retries=3 \
  CMD python -c "import urllib.request;urllib.request.urlopen('http://127.0.0.1:8080/healthz')"
CMD ["uvicorn", "homebase.api:app", "--host", "0.0.0.0", "--port", "8080"]
