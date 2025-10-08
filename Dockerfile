# Use lightweight, modern Python base
FROM python:3.12-slim

# Set working directory
WORKDIR /app

# Install system dependencies
RUN apt-get update && apt-get install -y build-essential && rm -rf /var/lib/apt/lists/*

# Copy and install dependencies first (for layer caching)
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Copy app code
COPY . .

# Optional: include credentials only if deploying to GCP
# (on Azure, credentials come from env variable)
COPY service_account.json /app/service_account.json

# Let the app decide based on CLOUD_PROVIDER
ENV CLOUD_PROVIDER="gcp"
ENV PORT=8080

# Expose the port (not strictly required but useful for clarity)
EXPOSE 8080

# --- ENTRYPOINT LOGIC ---
# Cloud Run and local: Uvicorn
# Azure App Service: Gunicorn (automatically wraps Uvicorn)
# Use a conditional entrypoint that supports both
CMD ["sh", "-c", "gunicorn -k uvicorn.workers.UvicornWorker main:app --bind 0.0.0.0:${PORT}"]
