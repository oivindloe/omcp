FROM python:3.15-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    DROPBOX_CREDENTIALS_FILE=/credentials/dropbox

WORKDIR /app

COPY --from=ghcr.io/astral-sh/uv:0.7.12 /uv /usr/local/bin/uv
COPY dropbox/pyproject.toml .
RUN uv pip install --system --no-cache -r pyproject.toml

COPY dropbox/app ./app
COPY _shared/tool_guard.py ./tool_guard.py
COPY _shared/http_run.py ./http_run.py
COPY _shared/call_log.py ./call_log.py

EXPOSE 9191

CMD ["python", "-m", "app.server"]
