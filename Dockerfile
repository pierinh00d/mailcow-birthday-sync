FROM python:3.13-slim

ENV PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

RUN pip install requests \
 && useradd --system --no-create-home --uid 10001 birthday

WORKDIR /app
COPY birthday_sync.py .

USER 10001
ENTRYPOINT ["python", "/app/birthday_sync.py"]
