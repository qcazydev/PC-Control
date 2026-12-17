FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt && mkdir /data && chown 10001 /data
COPY server.py index.html Windows.txt Start-PC-Control.cmd PC-Control.* ./
ENV DB_PATH=/data/control.db
USER 10001
EXPOSE 8080
CMD ["python","-u","server.py"]
