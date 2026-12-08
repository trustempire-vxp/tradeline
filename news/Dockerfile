FROM python:3.13-slim
WORKDIR /app
COPY news/requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY common/ /app/common/
COPY news/news.py news/sources.yaml ./
USER nobody
CMD ["python", "-u", "news.py"]
