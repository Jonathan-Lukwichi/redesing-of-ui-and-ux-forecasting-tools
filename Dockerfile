# ---------- Stage 1: build the React frontend ----------
FROM node:20-alpine AS frontend
WORKDIR /build
COPY package.json package-lock.json ./
RUN npm ci
COPY vite.config.js index.html ./
COPY public ./public
COPY src ./src
RUN npm run build

# ---------- Stage 2: Python backend serving API + built frontend ----------
FROM python:3.12-slim
WORKDIR /app

COPY api/requirements.lock .
RUN pip install --no-cache-dir -r requirements.lock

COPY api/ .

# The msc-modelling handover artefacts normally arrive as a git submodule.
# If the build context didn't include them (submodules not checked out),
# fetch them directly — the repo is public. Pinned to the submodule's commit,
# not a branch, so new thesis commits can never change a deploy by surprise.
# Keep MSC_MODELLING_SHA equal to `git ls-tree HEAD api/external/msc-modelling`.
ARG MSC_MODELLING_SHA=21dc4c354058b7623b2d06e3ac872c62623da900
RUN if [ ! -f external/msc-modelling/artefacts/handover_to_webapp/task1_daily_arrivals/metrics/headline.json ]; then \
      apt-get update && apt-get install -y --no-install-recommends git ca-certificates \
      && rm -rf /var/lib/apt/lists/* \
      && rm -rf external/msc-modelling \
      && git init -q external/msc-modelling \
      && git -C external/msc-modelling fetch -q --depth 1 \
           https://github.com/Jonathan-Lukwichi/msc-modelling.git ${MSC_MODELLING_SHA} \
      && git -C external/msc-modelling checkout -q FETCH_HEAD ; \
    fi

COPY --from=frontend /build/dist ./static

# Run as an unprivileged user. It owns /app because the app writes its audit
# log and action store under /app/data.
RUN useradd --create-home --uid 10001 app && chown -R app:app /app
USER app

ENV PORT=8000
# Limit glibc malloc arenas — cuts memory fragmentation on small instances.
ENV MALLOC_ARENA_MAX=2
EXPOSE 8000
CMD ["sh", "-c", "uvicorn main:app --host 0.0.0.0 --port ${PORT:-8000}"]
