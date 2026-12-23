FROM node:24-alpine AS ui
WORKDIR /ui
COPY s18_coding_agent/workbench/ui/package*.json ./
RUN npm ci
COPY s18_coding_agent/workbench/ui/ ./
RUN npm run build

FROM python:3.11-slim-bookworm
ENV PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1
RUN apt-get -o Acquire::Retries=3 update && apt-get -o Acquire::Retries=3 install -y --no-install-recommends git ripgrep curl ca-certificates && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY s18_coding_agent/workbench/requirements.lock ./requirements.lock
RUN pip install --no-deps -r requirements.lock
# Pyright 的 Node 运行时需要 libatomic；单独缓存以避免源代码变化重装依赖。
RUN apt-get -o Acquire::Retries=3 update && apt-get -o Acquire::Retries=3 install -y --no-install-recommends libatomic1 && rm -rf /var/lib/apt/lists/*
COPY pyproject.toml ./
COPY s18_coding_agent/ ./s18_coding_agent/
COPY --from=ui /static/ /app/s18_coding_agent/workbench/static/
RUN pip install --no-deps .
RUN useradd --create-home --uid 1000 workbench && mkdir /data && chown workbench:workbench /data
USER workbench
EXPOSE 8000
CMD ["coding-workbench", "api", "--host", "0.0.0.0"]
