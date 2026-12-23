FROM golang:1.27.5-alpine@sha256:8a75a689dd0c842764e6df05ff6d8a06fd2c2824f3668352f747bef28e6b39fa AS builder

RUN apk add --no-cache ca-certificates git
RUN git clone --depth 1 --branch v0.29.9 https://github.com/juanfont/headscale.git /src/headscale \
    && test "$(git -C /src/headscale rev-parse HEAD)" = "22e4ee9a40b2d2a2ed2c189c10465fbf2b197323"

WORKDIR /src/headscale
COPY reverse-dns.patch /tmp/reverse-dns.patch
RUN git apply --check /tmp/reverse-dns.patch \
    && git apply /tmp/reverse-dns.patch

ENV CGO_ENABLED=0 GOTOOLCHAIN=local
RUN go test ./hscontrol/util -count=1
RUN go build -buildvcs=true -trimpath -o /out/headscale ./cmd/headscale \
    && /out/headscale version

FROM docker.io/headscale/headscale:0.29.9@sha256:283bc78297214ae91da36c90ac0ee71c81a98afc2d47e0f4bd1eecde049ae1c8
COPY --from=builder --chmod=0755 /out/headscale /ko-app/headscale
