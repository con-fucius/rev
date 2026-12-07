FROM python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016 AS dependencies
RUN python -m venv /opt/venv
COPY requirements.txt /tmp/requirements.txt
RUN /opt/venv/bin/python -m pip install --no-cache-dir --only-binary=:all: pip==26.3 \
    && /opt/venv/bin/python -m pip install --no-cache-dir --only-binary=:all: --no-deps -r /tmp/requirements.txt \
    && /opt/venv/bin/python -m pip check
ADD --checksum=sha256:e5d93b76317644615c115d83bfc827b38ed8d2bb2ce2895fbdacde8ce215c77f https://github.com/apache/doris-mcp-server/archive/refs/tags/0.6.1.tar.gz /tmp/upstream.tar.gz
RUN python -c "import tarfile; tarfile.open('/tmp/upstream.tar.gz').extractall('/tmp/source', filter='data')"

FROM python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016
RUN apt-get update && apt-get upgrade -y \
    && apt-get install -y --no-install-recommends libstdc++6 libgomp1 \
    && rm -rf /var/lib/apt/lists/* \
    && python -m pip uninstall -y pip \
    && groupadd --gid 10001 doris \
    && useradd --uid 10001 --gid 10001 --no-create-home --shell /usr/sbin/nologin doris \
    && mkdir -p /app/logs /app/config /app/data \
    && chown -R doris:doris /app
COPY --from=dependencies /opt/venv /opt/venv
WORKDIR /app
COPY --from=dependencies /tmp/source/doris-mcp-server-0.6.1/doris_mcp_server /app/doris_mcp_server
COPY --from=dependencies /tmp/source/doris-mcp-server-0.6.1/pyproject.toml /app/pyproject.toml
ENV PATH="/opt/venv/bin:$PATH" PYTHONPATH=/app PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 HOME=/tmp
USER 10001:10001
HEALTHCHECK --interval=5s --timeout=5s --start-period=40s --retries=20 \
    CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:3000/health', timeout=3).close()"]
CMD ["python", "-m", "doris_mcp_server.main", "--transport", "http", "--host", "0.0.0.0", "--port", "3000"]
