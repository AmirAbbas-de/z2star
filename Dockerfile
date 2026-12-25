FROM python:3.12-slim

WORKDIR /app
ENV PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 TZ=Asia/Tehran

COPY requirements.txt .
RUN pip install -r requirements.txt

COPY . .
RUN mkdir -p data

EXPOSE 8000
CMD ["python", "main.py"]
