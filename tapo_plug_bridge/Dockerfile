FROM python:3.12-slim
# python-kasa with TPAP support (ZeliardM feature/tpap, pinned), plus MQTT
RUN pip install --no-cache-dir "python-kasa @ https://github.com/ZeliardM/python-kasa/archive/8aa83923ee875a3b7e71c50e614af4f4b1ef7ba8.tar.gz" paho-mqtt==2.1.0
COPY bridge.py /app/bridge.py
CMD ["python", "-u", "/app/bridge.py"]
