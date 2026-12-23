FROM python:3.13-alpine

RUN apk add --no-cache tzdata \
    && addgroup -g 1000 progressarr \
    && adduser -D -u 1000 -G progressarr progressarr \
    && mkdir /config && chown progressarr:progressarr /config

WORKDIR /app
COPY progressarr ./progressarr

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PROGRESSARR_CONFIG=/config \
    PROGRESSARR_PORT=9797

USER progressarr
EXPOSE 9797
VOLUME /config
HEALTHCHECK --interval=60s --timeout=5s --start-period=10s \
    CMD wget -q -O /dev/null http://127.0.0.1:${PROGRESSARR_PORT}/health || exit 1

ENTRYPOINT ["python", "-m", "progressarr"]
