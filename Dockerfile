FROM python:3.12-slim AS app

COPY --from=ghcr.io/astral-sh/uv:0.8 /uv /usr/local/bin/uv

ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PROJECT_ENVIRONMENT=/opt/venv
ENV PATH=/opt/venv/bin:$PATH WHISTLE_DATA_DIR=/data PORT=8000

WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project
COPY src ./src
ARG GIT_SHA=dev
ENV WHISTLE_VERSION=$GIT_SHA
RUN uv sync --frozen --no-dev
EXPOSE 8000

# Home Assistant add-on (addon/config.yaml): runs as root on the Supervisor's /data, UI only via Ingress.
FROM app AS addon
ENV WHISTLE_DATA_DIR=/data/whistle WHISTLE_UI_CLIENT=172.30.32.2
COPY addon/run.sh /run.sh
CMD ["/run.sh"]

# Default target: the standalone image the whistle guest (CT 131) runs.
FROM app
# uid is fixed because the host's state volume is chowned to it (homelab-infra whistle/whistle.nix).
RUN useradd --uid 10001 --no-create-home whistle
USER 10001
CMD ["whistle-lab"]
