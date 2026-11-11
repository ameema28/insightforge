# InsightForge: Streamlit UI + in-process ADK agent pipeline.
# Single-stage, CPU only, runs as a non-root user, listens on $PORT (Cloud Run).
FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_ROOT_USER_ACTION=ignore \
    MPLCONFIGDIR=/tmp/matplotlib \
    PORT=8080

WORKDIR /app

# Dependencies first (layer cache). Exact versions come from constraints.txt.
# pytest + pytest-cov are installed so the full test suite can run inside
# this exact image (tests/ itself is not copied; mount it read-only).
COPY requirements.txt constraints.txt ./
RUN pip install -r requirements.txt pytest pytest-cov -c constraints.txt

COPY . .

RUN useradd --uid 10001 --create-home --shell /usr/sbin/nologin appuser
USER 10001

EXPOSE 8080

# Used by `docker run`; Cloud Run ignores Docker HEALTHCHECK.
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD python -c "import os, urllib.request; urllib.request.urlopen('http://127.0.0.1:%s/_stcore/health' % os.environ.get('PORT', '8080'), timeout=4)" || exit 1

# Visitor-facing flags: no app menu (toolbarMode=minimal: no developer toolbar,
# Deploy button or theme picker; the theme is locked to dark), no tracebacks in
# the browser, no file watcher, and no startup URL banner (which in headless
# mode also looks up the public IP via an outbound HTTP request).
CMD ["sh", "-c", "exec streamlit run app.py --server.port=${PORT:-8080} --server.address=0.0.0.0 --server.headless=true --server.maxUploadSize=${MAX_UPLOAD_MB:-10} --browser.gatherUsageStats=false --client.toolbarMode=minimal --client.showErrorDetails=none --server.fileWatcherType=none --logger.hideWelcomeMessage=true"]
