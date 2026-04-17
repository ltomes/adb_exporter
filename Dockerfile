# ---- build stage: install deps against a full Python image --------------
# Python version must match the distroless runtime below (Debian 12 → 3.11).
FROM python:3.11-slim AS build

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir --prefix=/install -r requirements.txt

# ---- runtime stage: distroless, no shell / apt / busybox ----------------
FROM gcr.io/distroless/python3-debian12:nonroot

COPY --from=build /install /usr/local
COPY exporter.py /app/exporter.py

# Distroless python does not add /usr/local/lib/pythonX.Y/site-packages to sys.path,
# so point PYTHONPATH at where the build stage's `pip install --prefix=/install` landed.
ENV PYTHONPATH=/usr/local/lib/python3.11/site-packages

WORKDIR /app
EXPOSE 9101

# Distroless :nonroot is UID 65532. Key files mounted at /keys must be
# readable by this UID (chown on the host, or set mode 0644).
USER nonroot

# Exec-form healthcheck — no shell available in distroless.
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
  CMD ["/usr/bin/python3", "-c", "import os,urllib.request; urllib.request.urlopen('http://127.0.0.1:' + os.environ.get('LISTEN_PORT','9101') + '/metrics', timeout=4)"]

# ENTRYPOINT is /usr/bin/python3 (inherited from the base image);
# -u keeps stdout unbuffered so logs aren't swallowed.
CMD ["-u", "/app/exporter.py"]
