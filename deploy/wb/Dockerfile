FROM python:3.12-alpine AS source
RUN apk add --no-cache git
WORKDIR /integration
COPY deploy/wb/prepare_source.py deploy/wb/prepare_source.py
COPY dev/apply_upstream_patches.py dev/apply_upstream_patches.py
COPY dev/upstream-patches dev/upstream-patches
RUN python deploy/wb/prepare_source.py /upstream

FROM golang:1.27.4-alpine AS build
ARG GOPROXY=https://proxy.golang.org,direct
ENV GOPROXY=${GOPROXY} CGO_ENABLED=0 GOMAXPROCS=2 GOFLAGS=-p=2
WORKDIR /src
COPY --from=source /upstream .
RUN go build -mod=readonly -trimpath -ldflags="-s -w" -o /out/wb2api ./cmd/server \
 && go build -mod=readonly -trimpath -ldflags="-s -w" -o /out/signin_bin ./cmd/signin \
 && go build -mod=readonly -trimpath -ldflags="-s -w" -o /out/login ./cmd/login \
 && go build -mod=readonly -trimpath -ldflags="-s -w" -o /out/credit ./cmd/credit \
 && go build -mod=readonly -trimpath -ldflags="-s -w" -o /out/trial_bin ./cmd/trial \
 && go build -mod=readonly -trimpath -ldflags="-s -w" -o /out/activity_bin ./cmd/activity

FROM alpine:3.20
RUN apk add --no-cache wget ca-certificates tzdata python3 bash \
 && adduser -D -u 10001 app \
 && mkdir -p /app/auths /app/data \
 && chown -R app:app /app
WORKDIR /app
COPY --from=build /out/ /app/
COPY --from=source /upstream/login.sh /upstream/signin.sh /upstream/credit.sh /upstream/trial.sh /app/
COPY --from=source /upstream/scripts/ /app/scripts/
COPY --from=source /upstream/config.example.json /app/config.json
COPY --from=source /upstream/.upstream-id /app/.upstream-id
RUN sed -i 's/\r$//' /app/*.sh /app/scripts/*.py \
 && chmod 755 /app/*.sh /app/scripts/*.py
USER 10001:10001
EXPOSE 7863
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s \
  CMD wget -qO- http://127.0.0.1:7863/healthz || exit 1
ENTRYPOINT ["/app/wb2api", "-config", "/app/config.json"]
