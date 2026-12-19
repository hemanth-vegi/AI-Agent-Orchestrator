# AI-Agent-Orchestrator: Lean production container
FROM python:3.11-slim

# Prevent Python from writing .pyc files and enable unbuffered output
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    HOST=0.0.0.0 \
    PORT=8765

# Create a non-root system user and group
RUN groupadd -g 10001 orchestrator && \
    useradd -u 10001 -g orchestrator -m -s /bin/bash orchestrator

WORKDIR /app

# Install dependencies
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Copy application source code
COPY --chown=orchestrator:orchestrator . .

# Ensure state and logs directories exist and are writable
RUN mkdir -p /app/logs /app/state && \
    chown -R orchestrator:orchestrator /app/logs /app/state

# Switch to non-root user
USER orchestrator

# Expose orchestrator proxy port
EXPOSE 8765

# Healthcheck probe using Python stdlib (no external curl dependency required)
HEALTHCHECK --interval=30s --timeout=5s --start-period=5s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8765/health', timeout=3)" || exit 1

# Launch the orchestrator proxy server
ENTRYPOINT ["python", "orchestrator_proxy.py"]
