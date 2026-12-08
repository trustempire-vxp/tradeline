FROM python:3.13-slim
WORKDIR /app
COPY watchdog/requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY common/ /app/common/
COPY watchdog/watchdog.py .
USER nobody
CMD ["python", "-u", "watchdog.py"]
