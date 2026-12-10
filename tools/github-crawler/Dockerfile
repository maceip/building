FROM python:3.13-slim

WORKDIR /app

COPY crawler ./crawler
COPY main.py cloud_main.py ./

ENV PYTHONUNBUFFERED=1
ENV HOST=0.0.0.0
ENV PORT=8080
ENV CRAWLER_DATA_DIR=/tmp/crawler-data

EXPOSE 8080
CMD ["python3", "cloud_main.py"]
