FROM nginxinc/nginx-unprivileged:1.31-alpine
# The base image is labeled as nginx, and GHCR refuses a push labeled with another repo.
LABEL org.opencontainers.image.source=https://github.com/miguelarios/hermes-artifacts \
      org.opencontainers.image.url=https://github.com/miguelarios/hermes-artifacts \
      org.opencontainers.image.title=hermes-artifacts-web \
      org.opencontainers.image.description="Serves artifact pages, private unless shared" \
      org.opencontainers.image.licenses=MIT
COPY nginx.conf /etc/nginx/nginx.conf
COPY templates /srv/templates
COPY ui /srv/ui
COPY brand /srv/brand
COPY render-config.sh /render-config.sh
EXPOSE 8080
HEALTHCHECK --interval=30s --timeout=5s --retries=3 CMD curl -fsS -o /dev/null http://127.0.0.1:8080/healthz
ENTRYPOINT ["/render-config.sh"]
CMD ["nginx", "-g", "daemon off;"]
