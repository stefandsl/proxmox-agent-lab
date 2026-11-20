FROM python:3.12-slim@sha256:ccc7089399c8bb65dd1fb3ed6d55efa538a3f5e7fca3f5988ac3b5b87e593bf0
LABEL org.pal.component="gateway"
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app
COPY requirements.lock ./
RUN pip install --no-cache-dir --require-hashes --only-binary=:all: -r requirements.lock
COPY palgw/ palgw/
# uid 1000 matches the upstream services, so the console can clean snapshots in the shared data volume.
RUN groupadd -g 1000 pal && useradd -r -u 1000 -g pal pal && mkdir -p /data/pal /data/screenbox && chown pal:pal /data/pal
USER pal
EXPOSE 8080
HEALTHCHECK --interval=30s --timeout=5s --retries=3 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/lab/healthz', timeout=3)" || exit 1
CMD ["python", "-m", "palgw.app"]
