# DARA — Pre-warmed Go Sandbox Image
# Pre-compiles Go stdlib packages into GOCACHE=/tmp/.cache/go-build so ephemeral
# network_mode="none" sibling sandboxes run `go test` in ~1s instead of >110s.

FROM golang:1.22-alpine

ENV GOCACHE=/tmp/.cache/go-build \
    GOPROXY=off

RUN mkdir -p /tmp/.cache/go-build \
    && go build std \
    && chmod -R a+rwX /tmp/.cache/go-build

WORKDIR /app
