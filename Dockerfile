FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    DATA_DIR=/data

WORKDIR /app

# Install dependencies first for better layer caching.
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY src/ ./src/
ENV PYTHONPATH=/app/src

# Run as a non-root user; /data is a mounted volume for persistent state.
RUN useradd --create-home --uid 10001 tracker \
    && mkdir -p /data && chown tracker:tracker /data
VOLUME ["/data"]
USER tracker

CMD ["python", "-m", "predict_tracker"]
