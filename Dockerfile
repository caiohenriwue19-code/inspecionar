FROM mcr.microsoft.com/playwright/python:v1.50.0-jammy
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY . .
CMD gunicorn app:app --bind 0.0.0.0:${PORT:-10000} --workers 1 --timeout 90
