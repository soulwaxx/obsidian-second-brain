# Linux environment for `bash tests/container.sh`, which passes the versions that CI uses.
ARG NODE_VERSION
ARG PYTHON_VERSION
FROM node:${NODE_VERSION}-bookworm AS node

FROM python:${PYTHON_VERSION}-bookworm
RUN apt-get update && apt-get install -y --no-install-recommends git jq shellcheck && rm -rf /var/lib/apt/lists/*
COPY --from=node /usr/local/bin/node /usr/local/bin/node
COPY --from=node /usr/local/lib/node_modules /usr/local/lib/node_modules
RUN ln -s ../lib/node_modules/npm/bin/npm-cli.js /usr/local/bin/npm \
  && ln -s ../lib/node_modules/npm/bin/npx-cli.js /usr/local/bin/npx
ARG NPM_VERSION
ARG PI_VERSION
ARG CLAUDE_VERSION
RUN npm install --global "npm@${NPM_VERSION}" --ignore-scripts --no-fund \
  && npm install --global --strict-allow-scripts \
    --allow-scripts=@anthropic-ai/claude-code,@google/genai,protobufjs \
    "@earendil-works/pi-coding-agent@${PI_VERSION}" "@anthropic-ai/claude-code@${CLAUDE_VERSION}"
COPY requirements-ci.txt /tmp/requirements-ci.txt
RUN python -m pip install --no-cache-dir --requirement /tmp/requirements-ci.txt
# Permission tests need an ordinary user: root ignores file modes.
RUN useradd --create-home tester && install -d -o tester -g tester /home/tester/repo
USER tester
WORKDIR /home/tester/repo
