FROM python:3.12-slim
# adb-shell is the library Home Assistant's own Android integration uses
RUN pip install --no-cache-dir adb-shell==0.4.4 paho-mqtt==2.1.0
COPY keeper.py /app/keeper.py
CMD ["python", "-u", "/app/keeper.py"]
