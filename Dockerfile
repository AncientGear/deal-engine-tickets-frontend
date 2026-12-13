# Multi-architecture base; the workflow selects a single native target explicitly.
FROM nginxinc/nginx-unprivileged:1.28-alpine

# Keep the server unprivileged and support React client-side routes.
# /etc/nginx/conf.d in nginx-unprivileged is owned by uid 101 (build verified).
USER 101:101
RUN printf '%s\n' \
    'server {' \
    '  listen 8080;' \
    '  server_name _;' \
    '  root /usr/share/nginx/html;' \
    '  access_log /dev/stdout;' \
    '  error_log /dev/stderr warn;' \
    '  index index.html;' \
    '  location / { try_files $uri $uri/ /index.html; }' \
    '  location = /index.html { add_header Cache-Control "no-store" always; }' \
    '  location /assets/ { try_files $uri =404; }' \
    '}' > /etc/nginx/conf.d/default.conf
COPY --chown=101:101 dist/ /usr/share/nginx/html/
EXPOSE 8080
HEALTHCHECK --interval=30s --timeout=3s --start-period=5s \
    CMD wget -q -O /dev/null http://127.0.0.1:8080/ || exit 1
# For readOnlyRootFilesystem Kubernetes pods, mount a writable emptyDir at /tmp.
# Bypass image entrypoint scripts: configuration is already complete.
ENTRYPOINT ["nginx", "-g", "daemon off;"]
