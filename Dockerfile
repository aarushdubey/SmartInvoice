FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PYTHONPATH=/app/code/src \
    APP_HOST=0.0.0.0 APP_PORT=8080 SMARTINVOICE_DB=/state/smartinvoice.sqlite3
WORKDIR /app
COPY code/requirements.txt /app/code/requirements.txt
COPY code/vendor/linux/ /tmp/wheels/
RUN python -m pip install --no-index --no-cache-dir --find-links=/tmp/wheels -r code/requirements.txt \
    && rm -rf /tmp/wheels \
    && mkdir /state && chown 65532:65532 /state
COPY code/src/ code/src/
COPY code/test/ code/test/
COPY code/vendor/tessdata/ code/vendor/tessdata/
COPY ["docs/Data and FAQs/data.zip", "docs/Data and FAQs/outcome.xlsx", "docs/Data and FAQs/payment-request-template.json", "docs/Data and FAQs/"]
USER 65532:65532
EXPOSE 8080
HEALTHCHECK --interval=15s --timeout=3s --start-period=25s \
    CMD python -c "import os,urllib.request; urllib.request.urlopen('http://127.0.0.1:'+os.environ['APP_PORT']+'/health',timeout=2).close()"
CMD ["python", "-m", "smartinvoice"]
