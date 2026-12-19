FROM node:24-bookworm-slim AS packages
WORKDIR /opt/wechaty
COPY package.json package-lock.json ./
RUN npm ci --omit=dev --ignore-scripts --no-audit --no-fund
FROM packages AS host
RUN install -d -o 65532 -g 65532 -m 0700 /run/wechaty /var/lib/wechaty
COPY bridge.mjs journal.mjs host.mjs pairing.mjs ./
USER 65532:65532
ENV HOME=/tmp
CMD ["node","host.mjs"]
