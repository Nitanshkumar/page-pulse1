FROM python:3.12-slim

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app/ ./app/

ENV CACHE_TTL_SECONDS=300 \
    MAX_CONCURRENT_AUDITS=10 \
    RATE_LIMIT_MAX_REQUESTS=30 \
    RATE_LIMIT_WINDOW_SECONDS=60

EXPOSE 8000

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
