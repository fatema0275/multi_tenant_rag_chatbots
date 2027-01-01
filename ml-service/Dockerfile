FROM python:3.11-slim

WORKDIR /app

# System dependencies for PDF OCR and browser rendering
RUN apt-get update && apt-get install -y --no-install-recommends \
    tesseract-ocr \
    poppler-utils \
    && rm -rf /var/lib/apt/lists/*

# Install Python dependencies
COPY requirements-crawl.txt .
RUN pip install --no-cache-dir -r requirements-crawl.txt

# Install Chromium and its required system libraries
RUN playwright install --with-deps chromium

# Copy the crawler application
COPY . .

ENV PYTHONPATH=/app
ENV PYTHONUNBUFFERED=1

CMD ["sh", "-c", "gunicorn --workers 1 --threads 4 --timeout 120 --bind 0.0.0.0:${PORT:-10000} 'crawl_service.app:create_app()'"]