FROM nginxinc/nginx-unprivileged:1.31-alpine
COPY nginx.conf /etc/nginx/nginx.conf
COPY templates /srv/templates
COPY ui /srv/ui
COPY brand /srv/brand
COPY render-config.sh /render-config.sh
EXPOSE 8080
HEALTHCHECK --interval=30s --timeout=5s --retries=3 CMD curl -fsS -o /dev/null http://127.0.0.1:8080/healthz
ENTRYPOINT ["/render-config.sh"]
CMD ["nginx", "-g", "daemon off;"]
