# AIFT mail relay: dependency-free Node 22 service. The base image is pinned by
# an operator-verified digest passed from compose.yml (no floating tags).
ARG NODE_IMAGE
FROM ${NODE_IMAGE}
WORKDIR /app
COPY package.json ./
COPY src ./src
COPY ui ./ui
ENV NODE_ENV=production
USER 10001:10001
EXPOSE 8787
HEALTHCHECK --interval=30s --timeout=5s --retries=3 CMD ["node", "-e", "fetch('http://127.0.0.1:8787/healthz').then(r=>process.exit(r.ok?0:1)).catch(()=>process.exit(1))"]
CMD ["node", "src/main.mjs"]
