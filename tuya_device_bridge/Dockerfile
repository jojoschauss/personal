FROM python:3.12-slim
RUN pip install --no-cache-dir tinytuya==1.21.1 paho-mqtt==2.1.0 tuya-device-sharing-sdk==0.2.15
COPY bridge.py /app/bridge.py
CMD ["python", "-u", "/app/bridge.py"]
