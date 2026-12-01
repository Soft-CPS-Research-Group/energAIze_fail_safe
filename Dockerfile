FROM python:3.11-slim@sha256:7032841967d07aa3353905945dc186901c89b6b319c61425f4439f677a4a8a34
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 \
    FAIL_SAFE_CONFIG=/etc/energaize/fail-safe.json \
    FAIL_SAFE_INSTALLATION=/etc/energaize/installation.json \
    FAIL_SAFE_POLICY=/etc/energaize/policy.json \
    FAIL_SAFE_TOKEN_FILE=/run/secrets/fail-safe-token \
    FAIL_SAFE_STATE=/var/lib/energaize/fail-safe/state.sqlite3
WORKDIR /app
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt \
    && mkdir -p /var/lib/energaize/fail-safe \
    && chown 10001:10001 /var/lib/energaize/fail-safe
COPY energAIze_fail_safe ./energAIze_fail_safe
USER 10001:10001
EXPOSE 8080
HEALTHCHECK --interval=10s --timeout=2s --retries=3 \
    CMD ["python", "-c", "from urllib.request import urlopen; urlopen('http://127.0.0.1:8080/readyz', timeout=1).close()"]
CMD ["python", "-m", "uvicorn", "energAIze_fail_safe.api:create_app", "--factory", "--host", "0.0.0.0", "--port", "8080", "--limit-concurrency", "128", "--no-access-log"]
