FROM python:3.12-slim@sha256:ccc7089399c8bb65dd1fb3ed6d55efa538a3f5e7fca3f5988ac3b5b87e593bf0
LABEL org.pal.component="gateway"
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app
COPY requirements.lock ./
RUN pip install --no-cache-dir --require-hashes --only-binary=:all: -r requirements.lock
COPY palgw/ palgw/
# noVNC 1.7.0 (MPL-2.0) for the screen of Proxmox VM computers. Pinned by commit and SHA-256 of the archive.
ARG NOVNC_URL=https://codeload.github.com/novnc/noVNC/tar.gz/63107bd06d9e1f6136ff21aeda8cd62cbf0d433e
ARG NOVNC_SHA256=06dac239be3973ed79a00e357a68aab996e6ed2fd496ee2cc6e6a34020344ac9
RUN python -I -c 'import hashlib, io, os, sys, tarfile, urllib.request; \nurl, want = sys.argv[1], sys.argv[2]; data = urllib.request.urlopen(url, timeout=120).read(); \ngot = hashlib.sha256(data).hexdigest(); \nsys.exit("noVNC digest mismatch: " + got) if got != want else None; \ntar = tarfile.open(fileobj=io.BytesIO(data)); root = tar.getnames()[0].split("/")[0]; \nkeep = [m for m in tar.getmembers() if m.isfile() and m.name.split("/")[1:2] in (["core"], ["vendor"]) or m.name == root + "/LICENSE.txt"]; \n[setattr(m, "name", m.name[len(root) + 1:]) for m in keep]; \ntar.extractall("palgw/static/novnc", members=keep, filter="data")' "$NOVNC_URL" "$NOVNC_SHA256" \n && test -f palgw/static/novnc/core/rfb.js && test -f palgw/static/novnc/LICENSE.txt
# uid 1000 matches the upstream services, so the console can clean snapshots in the shared data volume.
RUN groupadd -g 1000 pal && useradd -r -u 1000 -g pal pal && mkdir -p /data/pal /data/screenbox && chown pal:pal /data/pal
USER pal
EXPOSE 8080
HEALTHCHECK --interval=30s --timeout=5s --retries=3 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/lab/healthz', timeout=3)" || exit 1
CMD ["python", "-m", "palgw.app"]
