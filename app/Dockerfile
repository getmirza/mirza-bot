# Dependency list only, without the project version. pyproject.toml changes on
# every release (version bump); requirements.in changes only when a dependency
# does, so the install layer below stays cached and is shared on disk by every
# release built on this host.
FROM python:3.13-slim AS deps-spec

COPY pyproject.toml /src/pyproject.toml
RUN python -c 'import tomllib; d = tomllib.load(open("/src/pyproject.toml", "rb")); open("/src/requirements.in", "w").write("\n".join(d["project"]["dependencies"]) + "\n")'


FROM python:3.13-slim AS fast-uv

WORKDIR /app

RUN python -m pip install --no-cache-dir uv==0.12.19

# tgcrypto (Kurigram MTProto acceleration) builds a C extension at install time.
RUN apt-get update && apt-get install -y --no-install-recommends gcc libc6-dev \
    && rm -rf /var/lib/apt/lists/*

COPY --from=deps-spec /src/requirements.in requirements.in

RUN uv pip install --system --no-cache-dir --upgrade -r requirements.in \
    && find /usr/local/lib/python3.13/site-packages -name '__pycache__' -type d -prune -exec rm -rf {} +


# The project itself (no dependencies): only its dist-info, which
# utils/version.py and the runtime handlers read for the release version.
FROM fast-uv AS project

COPY pyproject.toml pyproject.toml
RUN uv pip install --system --no-cache-dir --no-deps . \
    && mkdir -p /dist \
    && cp -a /usr/local/lib/python3.13/site-packages/mirza_bot-*.dist-info /dist/


FROM python:3.13-slim AS fast-server

# ffmpeg only: the "listen" button turns mp3 into an ogg/opus voice message
# (apps/bots/common/audio_convert.py). pandoc (200 MB) was removed earlier
# because nothing called it.
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg \
    && rm -rf /var/lib/apt/lists/*

# Copy installed site-packages from build stage (same layer across releases),
# then the per-release project metadata.
COPY --from=fast-uv /usr/local/lib/python3.13/site-packages /usr/local/lib/python3.13/site-packages
COPY --from=project /dist/ /usr/local/lib/python3.13/site-packages/

WORKDIR /app

RUN addgroup --system --gid 1000 user \
    && adduser --system --uid 1000 --ingroup user --disabled-password --gecos '' --home /home/user user \
    && mkdir /app/logs \
    && chown -R user:user /app/logs

USER user
# Commit of the code, added to the Sentry release (optional build arg).
ARG GIT_SHA=""
ENV GIT_SHA=${GIT_SHA}
# Copy application code (tests and tool caches are in .dockerignore)
COPY --chown=user:user . .

CMD [ "python", "main.py" ]
