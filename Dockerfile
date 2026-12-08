FROM mcr.microsoft.com/playwright/python:v1.65.3-noble

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

# Cấp quyền ghi cho non-root user (Hugging Face Spaces chạy bằng UID 1000)
RUN mkdir -p /app/data && chmod -R 777 /app/data && chmod 777 /app

ENV PYTHONUNBUFFERED=1
ENV HOME=/tmp
EXPOSE 7860
CMD ["sh", "-c", "python -m src.web_ui --host 0.0.0.0 --port ${PORT:-7860}"]
