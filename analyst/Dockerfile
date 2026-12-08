FROM python:3.13-slim
WORKDIR /app
COPY analyst/requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY common/ /app/common/
COPY analyst/analyst.py ./
USER nobody
CMD ["python", "-u", "analyst.py"]
