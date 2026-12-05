# SmartInvoice AI (UC05 / Team 22)
# Builds with NO internet: Python wheels (code/wheels) and the Tesseract OCR packages (code/debs) are in the repo.
# Base image pinned by digest so the vendored Debian 12 packages always match it.
FROM python:3.12-slim-bookworm@sha256:44cf1793efa7c7a476bb0f2cff81443f4a072c90c1cb127e2924933daa3e8c64

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app/code \
    APP_PORT=8080 \
    SMARTINVOICE_DB_PATH=/app/data/smartinvoice.db \
    SMARTINVOICE_LLM_MODE=offline

WORKDIR /app

# OCR engine for scanned PDFs, installed offline. If it ever fails, the app still runs and routes
# scanned documents to Need Review ("OCR unavailable") instead of guessing.
COPY code/debs /tmp/debs
RUN (dpkg -i /tmp/debs/*.deb >/dev/null 2>&1 && tesseract --version 2>&1 | head -n 1) \
      || echo "WARNING: tesseract not installed; scanned PDFs will be sent to human review"; \
    rm -rf /tmp/debs

COPY code/requirements.txt code/requirements.txt
COPY code/wheels /tmp/wheels
RUN pip install --no-cache-dir --no-index --find-links=/tmp/wheels -r code/requirements.txt && rm -rf /tmp/wheels

COPY pytest.ini pytest.ini
COPY code/src code/src
COPY code/test code/test
COPY ["docs/Data and FAQs/", "docs/Data and FAQs/"]

RUN useradd --create-home --uid 10001 appuser && mkdir -p /app/data && chown -R appuser /app
USER appuser

EXPOSE 8080
HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
    CMD python -c "import os,urllib.request; urllib.request.urlopen('http://127.0.0.1:%s/health' % os.environ.get('APP_PORT','8080'), timeout=4)" || exit 1

CMD ["sh", "-c", "exec uvicorn src.api:app --host 0.0.0.0 --port ${APP_PORT:-8080} --workers ${SMARTINVOICE_API_WORKERS:-2}"]
