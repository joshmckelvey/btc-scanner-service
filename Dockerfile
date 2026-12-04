FROM python:3.12-slim
RUN apt-get update && apt-get install -y --no-install-recommends tesseract-ocr tesseract-ocr-eng && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY scanner ./scanner
ENV PYTHONUNBUFFERED=1 OMP_THREAD_LIMIT=1 SCAN_WORKERS=1
# one process, one scan at a time. Page images are rendered one at a time in the app.
CMD ["sh", "-c", "uvicorn scanner.api:app --host 0.0.0.0 --port ${PORT:-10000} --workers 1"]
