# Container for the AI code review action. The base image is pinned by digest, so a
# build today and a build next month start from the same bytes. Dependabot updates it.
FROM python:3.15-slim@sha256:614f36057c9e5cc2d5e0f537d9e6986170e27bc010d05aefe969ab3e11da9f5f AS build

# Install the dependencies into a virtual environment that the final stage copies.
# --require-hashes refuses any package that is not exactly the one in requirements.txt.
WORKDIR /build
COPY requirements.txt .
RUN python -m venv --without-pip /opt/venv \
    && pip --python /opt/venv/bin/python install --no-cache-dir --require-hashes -r requirements.txt


FROM python:3.15-slim@sha256:614f36057c9e5cc2d5e0f537d9e6986170e27bc010d05aefe969ab3e11da9f5f

# Don't write .pyc files, and print logs straight away (no buffering).
ENV PATH=/opt/venv/bin:$PATH \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app/src

# The bot never installs anything, so the final image has no pip.
# UID 1001 matches the "runner" user on GitHub-hosted runners, so the files GitHub
# mounts into the container stay readable and writable.
RUN pip uninstall --yes --quiet --root-user-action=ignore pip \
    && useradd --uid 1001 --create-home bot

COPY --from=build /opt/venv /opt/venv
WORKDIR /app
COPY src/ ./src/
COPY prompts/ ./prompts/
USER 1001

# An absolute path, because GitHub starts the container in its own working directory.
ENTRYPOINT ["/opt/venv/bin/python", "-m", "reviewer.main"]
