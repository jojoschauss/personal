FROM python:3.12-slim
RUN pip install --no-cache-dir playwright==1.63.0 paho-mqtt==2.1.0 \
 && playwright install --with-deps chromium \
 && rm -rf /var/lib/apt/lists/*
COPY hotline_watch.py app.py /app/
WORKDIR /app
CMD ["python", "-u", "/app/app.py"]
