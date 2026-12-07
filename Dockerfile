FROM python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016

WORKDIR /app
COPY requirements.txt constraints.txt ./
RUN python -m pip install --no-cache-dir --only-binary=:all: pip==26.3 \
    && python -m pip install --no-cache-dir --only-binary=:all: -r requirements.txt \
    && python -m pip check \
    && python -m pip uninstall --yes pip \
    && groupadd --gid 10001 revenue \
    && useradd --uid 10001 --gid 10001 --no-create-home --shell /usr/sbin/nologin revenue

COPY answers.py app_config.py app_store.py business_context.py manage.py native_runtime.py \
     report_query.py revenue_agent.py revenue_app.py sql_policy.py identity.py observability.py ./
COPY static/ ./static/
COPY content/synthetic-telecom-ke/ ./content/synthetic-telecom-ke/

ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 HOME=/tmp REVENUE_ENVIRONMENT=production
USER 10001:10001
EXPOSE 8080
STOPSIGNAL SIGTERM
HEALTHCHECK --interval=30s --timeout=5s --start-period=120s --retries=3 \
    CMD ["python", "-c", "import os,urllib.request,urllib.parse; host=urllib.parse.urlsplit(os.environ.get('REVENUE_ORIGIN','http://127.0.0.1:8080')).netloc; urllib.request.build_opener(urllib.request.ProxyHandler({})).open(urllib.request.Request('http://127.0.0.1:8080/health/live',headers={'Host':host}),timeout=3).close()"]
CMD ["python", "-m", "uvicorn", "revenue_app:configured_app", "--factory", "--host", "0.0.0.0", "--port", "8080", "--workers", "1", "--no-access-log", "--no-proxy-headers", "--no-server-header", "--timeout-graceful-shutdown", "35"]
