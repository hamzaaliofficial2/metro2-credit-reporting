# The reporting API. The bench and the CDC consumer run from the same image against the servicing DB.
FROM python:3.12-slim AS build
ENV PIP_NO_CACHE_DIR=1
WORKDIR /src
COPY pyproject.toml README.md ./
COPY src ./src
RUN pip wheel --wheel-dir /wheels .

FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 \
    METRO2_PG=postgresql://servicing:servicing@servicing-db:5432/servicing
COPY --from=build /wheels /wheels
RUN pip install /wheels/*.whl && rm -rf /wheels && useradd --create-home svc
WORKDIR /app
COPY sql ./sql
RUN mkdir -p data reports && chown -R svc /app
USER svc
EXPOSE 8620
HEALTHCHECK --interval=30s --timeout=3s CMD python -c "import urllib.request; urllib.request.urlopen('http://localhost:8620/healthz')"
CMD ["metro2", "serve", "--port", "8620"]
