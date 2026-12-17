FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt && mkdir -p /app/data /data && chown 10001 /app/data /data
COPY server.py index.html Windows.txt Start-PC-Control.cmd PC-Control.* ./
ENV DATA_DIR=/data
USER 10001
EXPOSE 8080
CMD ["python","-u","server.py"]
