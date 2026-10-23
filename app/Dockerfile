FROM python:3.13-slim AS fast-uv

WORKDIR /app

RUN python -m pip install --no-cache-dir uv==0.12.19

# tgcrypto (Kurigram MTProto acceleration) builds a C extension at install time.
RUN apt-get update && apt-get install -y --no-install-recommends gcc libc6-dev \
    && rm -rf /var/lib/apt/lists/*

COPY pyproject.toml pyproject.toml

# RUN uv sync --no-dev --no-cache --no-install-project
RUN uv pip install --system --no-cache-dir --upgrade .


FROM python:3.13-slim AS fast-server

# Install pandoc for MD→DOCX conversion
RUN apt-get update && apt-get install -y --no-install-recommends pandoc \
    && rm -rf /var/lib/apt/lists/*

# Copy installed site-packages from build stage
COPY --from=fast-uv /usr/local/lib/python3.13/site-packages /usr/local/lib/python3.13/site-packages

WORKDIR /app

RUN addgroup --system --gid 1000 user \
    && adduser --system --uid 1000 --ingroup user --disabled-password --gecos '' --home /home/user user \
    && mkdir /app/logs \
    && chown -R user:user /app/logs

USER user
# Commit of the code, added to the Sentry release (optional build arg).
ARG GIT_SHA=""
ENV GIT_SHA=${GIT_SHA}
# Copy application code
COPY --chown=user:user . .

CMD [ "python", "main.py" ]
