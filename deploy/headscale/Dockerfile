FROM golang:1.27.5-alpine@sha256:8a75a689dd0c842764e6df05ff6d8a06fd2c2824f3668352f747bef28e6b39fa AS builder

RUN apk add --no-cache ca-certificates git
RUN git clone --depth 1 --branch v0.29.8 https://github.com/juanfont/headscale.git /src/headscale \
    && test "$(git -C /src/headscale rev-parse HEAD)" = "5aeae67c551d681f79e14be45eddac093c604de8"

WORKDIR /src/headscale
COPY reverse-dns.patch /tmp/reverse-dns.patch
RUN git apply --check /tmp/reverse-dns.patch \
    && git apply /tmp/reverse-dns.patch

ENV CGO_ENABLED=0 GOTOOLCHAIN=local
RUN go test ./hscontrol/util -count=1
RUN go build -buildvcs=true -trimpath -o /out/headscale ./cmd/headscale \
    && /out/headscale version

FROM docker.io/headscale/headscale:0.29.8@sha256:f549a444481d7ab0ad8b506a7ee43cadb00001a20fbaec34b56f8ccb136735e0
COPY --from=builder --chmod=0755 /out/headscale /ko-app/headscale
