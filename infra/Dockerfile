# The live site's API as a Lambda container (spec: docs/specs/m7-ui-deploy.md, scope 5).
# Build from the repository root: docker build -f infra/Dockerfile .
FROM ghcr.io/astral-sh/uv:0.9.0 AS uv

FROM public.ecr.aws/docker/library/python:3.12-slim-trixie AS build
COPY --from=uv /uv /bin/uv
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never
WORKDIR /app
COPY pyproject.toml uv.lock README.md LICENSE ./
RUN uv sync --locked --no-dev --no-install-project
COPY src ./src
RUN uv sync --locked --no-dev --no-editable

FROM public.ecr.aws/docker/library/python:3.12-slim-trixie
# Turns Lambda events into HTTP requests, and streams the responses.
COPY --from=public.ecr.aws/awsguru/aws-lambda-adapter:1.1.0 /lambda-adapter /opt/extensions/lambda-adapter
COPY --from=build /app/.venv /app/.venv
COPY infra/litellm/config.yaml /app/litellm.yaml
WORKDIR /app
# HOME: only /tmp can be written in Lambda.
# AWS_LWA_*: stream; wait for the server to be ready; and let a start take longer than the 10 s
# that Lambda gives that phase.
ENV PATH=/app/.venv/bin:$PATH PYTHONUNBUFFERED=1 HOME=/tmp \
    MODEL_MODE=sdk LITELLM_CONFIG=/app/litellm.yaml \
    AWS_LWA_PORT=8080 AWS_LWA_READINESS_CHECK_PATH=/api/health \
    AWS_LWA_INVOKE_MODE=response_stream AWS_LWA_ASYNC_INIT=true
CMD ["python", "-m", "evidence_warden.api.live"]
