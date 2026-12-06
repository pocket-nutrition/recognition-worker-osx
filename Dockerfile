# The demo stub worker (website#224). The real worker runs on the owner's Mac with launchd (deploy/),
# since its models need that machine; in a container only the stub mode makes sense.
FROM python:3.12-slim

# ffmpeg decodes the uploads (clip duration, photo colours) in the same sandbox as the real worker.
RUN apt-get update \
 && apt-get install -y --no-install-recommends ffmpeg \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY worker/ ./worker/
COPY stub/ ./stub/

RUN useradd -r -u 1001 appuser
USER appuser

ENV WORKER_MODE=stub \
    WORKER_STUB_CONFIG=/app/stub/cases.yaml \
    PYTHONUNBUFFERED=1
CMD ["python", "-m", "worker.main"]
