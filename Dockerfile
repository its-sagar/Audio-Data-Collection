# syntax=docker/dockerfile:1.4
# 🧱 Force build for Cloud Run compatible platform
FROM --platform=linux/amd64 python:3.11-slim

# Set working directory
WORKDIR /app

# Install system dependencies
RUN apt-get update && apt-get install -y \
    gcc \
    libsndfile1 \
    && rm -rf /var/lib/apt/lists/*

# Upgrade pip and wheel
RUN pip install --no-cache-dir -U pip setuptools wheel

# Copy and install dependencies
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Copy project files
COPY . .

# Expose the Cloud Run port
ENV PORT=8080
EXPOSE 8080

# Run the app with uvicorn
# CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8080"]

# IMPORTANT: use shell form so $PORT is expanded
CMD exec uvicorn main:app \
    --host 0.0.0.0 \
    --port $PORT