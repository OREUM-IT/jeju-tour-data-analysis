# Weather minute collector (weather DB phase 2). Standard library + psycopg (pinned by hash).
# python:3.13-alpine, digest retrieved 2026-12-01 — same image as the refresh trigger.
FROM python:3.13-alpine@sha256:9ef1a599f863231c3d91e941389bfdc4a2d6070557243d54df1a4e57015b960e
COPY requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir --require-hashes --only-binary=:all: -r /tmp/requirements.txt && rm /tmp/requirements.txt
COPY collector.py /opt/oreumit/collector.py
USER 65534:65534
ENTRYPOINT ["python", "-u", "/opt/oreumit/collector.py"]
