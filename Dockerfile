FROM python:3.12-slim
RUN apt-get update && apt-get install -y --no-install-recommends tesseract-ocr tesseract-ocr-eng && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY requirements.txt .
COPY requirements-v9.txt .
RUN pip install --no-cache-dir -r requirements.txt -r requirements-v9.txt
COPY scanner ./scanner
COPY checker_v9 ./checker_v9
COPY btc_service.py .
ENV PYTHONUNBUFFERED=1 OMP_THREAD_LIMIT=1
# one worker + one scan at a time keeps memory flat
CMD ["sh", "-c", "uvicorn btc_service:app --host 0.0.0.0 --port ${PORT:-10000} --workers 1"]
