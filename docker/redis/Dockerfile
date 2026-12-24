# The official Redis image with Alpine's security updates applied at build
# time, for the same reason as docker/postgres/Dockerfile: a package Alpine
# has fixed is not waited for until Docker Library rebuilds the image.
#
# Redis 8.12: the version the demo server runs. 8.8 reaches its end of life on
# 2027-01-29, and redis-py supports 7.2 and every later release (README of
# redis-py 8.2). The base is pinned by tag and digest;
# .github/workflows/ci.yml tests against this exact base.
FROM redis:8.12.2-alpine@sha256:7c001f908c1ff6b7cb87fabf75dce17abea4de0f4a4a1e26d94a43a7c2a4ddb2

RUN apk upgrade --no-cache
