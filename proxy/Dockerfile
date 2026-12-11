# TLS reverse proxy: the official nginx image plus the OS security updates published since it was built.
# The configuration template stays a bind mount (docker-compose.yml), it is not part of the image.
FROM nginx:1.30-alpine
RUN apk upgrade --no-cache
