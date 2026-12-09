# syntax=docker/dockerfile:1.7
FROM python:3.14-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    DEBIAN_FRONTEND=noninteractive \
    TZ=Asia/Kolkata \
    PORT=8000 \
    HOST=0.0.0.0

WORKDIR /app

# Install system dependencies for Timezone (IST), WeasyPrint (Pango/Cairo/HarfBuzz),
# Hindi/Devanagari & multilingual Noto fonts, Poppler, and Tesseract OCR
RUN apt-get update && apt-get install -y --no-install-recommends \
    # Timezone data (required for ZoneInfo("Asia/Kolkata"))
    tzdata \
    # WeasyPrint rendering stack
    libpango-1.0-0 \
    libpangocairo-1.0-0 \
    libpangoft2-1.0-0 \
    libcairo2 \
    libharfbuzz0b \
    libharfbuzz-subset0 \
    libgdk-pixbuf-2.0-0 \
    libglib2.0-0 \
    libffi-dev \
    shared-mime-info \
    # Fonts (English + Hindi Devanagari matra shaping + Emoji)
    fontconfig \
    fonts-noto-core \
    fonts-deva \
    fonts-lohit-deva \
    fonts-noto-color-emoji \
    # PDF / OCR utilities
    poppler-utils \
    tesseract-ocr \
    tesseract-ocr-eng \
    tesseract-ocr-hin \
    # Healthcheck & TLS certificates
    ca-certificates \
    curl \
    && fc-cache -fv \
    && fc-list :lang=hi | grep -qi . \
    && apt-get clean \
    && rm -rf /var/lib/apt/lists/* /tmp/* /var/tmp/*

# Install Python dependencies first for optimal Docker layer caching
COPY requirements.txt /app/requirements.txt
RUN pip install --upgrade pip setuptools wheel \
    && pip install -r /app/requirements.txt

# Copy application source
COPY . /app

# Create runtime directories & switch to non-root user for security
RUN groupadd --gid 10001 appgroup \
    && useradd --uid 10001 --gid appgroup --shell /usr/sbin/nologin --create-home appuser \
    && mkdir -p /app/tmp_files /app/assets/logos \
    && chown -R appuser:appgroup /app

USER appuser

EXPOSE ${PORT}

HEALTHCHECK --interval=30s --timeout=10s --start-period=25s --retries=3 \
    CMD curl -fsS "http://127.0.0.1:${PORT}/health" || exit 1

CMD ["python", "main.py"]
