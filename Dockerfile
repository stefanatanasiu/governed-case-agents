# One image for the oversight console and the supervisor workflow (WP-03, ADR-002).
# Case state lives in /data: a mounted Azure Files share in Azure. The models are reached with a managed identity,
# so the image holds no secrets.
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    GCA_SCENARIO_DIR=/app/scenarios/eu-payment-order

WORKDIR /app
COPY pyproject.toml README.md ./
COPY src ./src
RUN pip install ".[ui,openai,foundry,telemetry,azure,drand]"
COPY scenarios ./scenarios

RUN useradd --uid 10001 --no-create-home --shell /usr/sbin/nologin gca && mkdir /data && chown gca /data
USER 10001
EXPOSE 8000
CMD ["gca", "--state", "/data", "serve", "--host", "0.0.0.0", "--port", "8000", "--model", "azure_openai"]
