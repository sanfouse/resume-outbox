FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 DATA_DIR=/data
WORKDIR /srv
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt && useradd --create-home runner && install -d -o runner -g runner -m 700 /data
COPY app app
USER runner
EXPOSE 8080
HEALTHCHECK --interval=20s --timeout=4s CMD python -c "from urllib.request import urlopen; urlopen('http://127.0.0.1:8080/health',timeout=3)"
CMD ["uvicorn", "app.web:app", "--host", "0.0.0.0", "--port", "8080", "--workers", "1", "--no-access-log"]
