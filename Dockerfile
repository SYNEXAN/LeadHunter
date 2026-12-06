FROM mcr.microsoft.com/playwright/python:v1.65.3-noble

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

ENV PYTHONUNBUFFERED=1
CMD ["sh", "-c", "python -m src.web_ui --host 0.0.0.0 --port ${PORT:-8080}"]
