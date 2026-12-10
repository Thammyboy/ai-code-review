# Container for the AI code review action.
# A slim Python base keeps the image small; the same image runs on every runner.
FROM python:3.13-slim

# Don't write .pyc files, and print logs straight away (no buffering).
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app/src

WORKDIR /app

# Install dependencies first so Docker can cache this layer between code changes.
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY src/ ./src/
COPY prompts/ ./prompts/

# Run as a non-root user. UID 1001 matches the "runner" user on GitHub-hosted
# runners, so files GitHub mounts into the container stay readable/writable.
RUN useradd --uid 1001 --create-home bot
USER 1001

ENTRYPOINT ["python", "-m", "reviewer.main"]
