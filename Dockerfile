# The monitor and its tools in a container: see docs/docker.md.
#
#   docker build -t 3d-print-monitor .                        # without the AI review
#   docker build --target with-claude -t 3d-print-monitor .   # with it

FROM python:3.13-slim AS build
RUN apt-get update && apt-get install -y --no-install-recommends gcc libc6-dev
WORKDIR /app
COPY requirements.txt .
RUN python -m venv /venv && /venv/bin/pip install --no-cache-dir -r requirements.txt
COPY . .
# Build the C renderer now, so the image needs no gcc, and for any CPU, since the image
# may run on an older one than it was built on. This fails the build if gcc does.
RUN RENDER_FAST_MARCH= /venv/bin/python -c "import render_fast, sys; sys.exit(render_fast.ERROR)"

FROM python:3.13-slim AS base
RUN apt-get update && apt-get install -y --no-install-recommends libgomp1 \
    && rm -rf /var/lib/apt/lists/*
# Anyone may write to the home folder, so the container can run as any user.
RUN mkdir -p /home/monitor/.config /home/monitor/.cache /home/monitor/.local/share \
    && chmod -R 777 /home/monitor
ENV HOME=/home/monitor PATH=/venv/bin:$PATH PYTHONUNBUFFERED=1
COPY --from=build /venv /venv
COPY --from=build /app /app
WORKDIR /app
USER 1000:1000
# The command is one of the scripts and its options, so the tools run too.
ENTRYPOINT ["python"]

# The AI review's agent, the Claude Code CLI: one file, which needs no Node to run.
FROM node:24-slim AS claude
ARG CLAUDE_VERSION=latest
RUN npm install -g "@anthropic-ai/claude-code@$CLAUDE_VERSION" \
    && cp -L "$(command -v claude)" /claude

FROM base AS with-claude
COPY --from=claude /claude /usr/local/bin/claude
ENV DISABLE_AUTOUPDATER=1
CMD ["monitor.py"]

# The last stage is the one built by default, and the one published.
FROM base
CMD ["monitor.py", "--no-ai"]
