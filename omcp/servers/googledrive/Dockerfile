FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    GOOGLE_SERVICE_ACCOUNT_FILE=/credentials/service-account.json

WORKDIR /app

COPY --from=ghcr.io/astral-sh/uv:0.7.12 /uv /usr/local/bin/uv
COPY googledrive/pyproject.toml .
RUN uv pip install --system --no-cache -r pyproject.toml

COPY googledrive/app ./app
COPY _shared/tool_guard.py ./tool_guard.py
COPY _shared/call_log.py ./call_log.py
COPY _shared/http_run.py ./http_run.py
COPY _shared/async_jobs.py ./async_jobs.py
COPY _shared/drive_media.py ./drive_media.py
COPY _shared/sheets_tab_csv.py ./sheets_tab_csv.py

EXPOSE 9191

CMD ["python", "-m", "app.server"]
