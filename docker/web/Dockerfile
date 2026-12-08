FROM python:3.12-alpine AS build

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app

COPY webapp ./webapp

RUN python -m compileall -q webapp


FROM python:3.12-alpine

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app

RUN addgroup -S app && adduser -S -G app app

COPY --from=build /app/webapp ./webapp

USER app

EXPOSE 9998

HEALTHCHECK --interval=30s --timeout=5s --retries=3 --start-period=5s \
    CMD python -c "import urllib.request; r=urllib.request.urlopen('http://127.0.0.1:9998/health', timeout=4); assert r.status == 200"

CMD ["python", "-m", "webapp.main"]
