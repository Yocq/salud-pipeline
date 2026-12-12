FROM python:3.13-slim
# tzdata por si la imagen base no trae /usr/share/zoneinfo (necesario para LOCAL_TZ)
RUN apt-get update && apt-get install -y --no-install-recommends tzdata && rm -rf /var/lib/apt/lists/* \
    && useradd -u 1000 -m app && mkdir /data && chown app:app /data
WORKDIR /app
COPY app/receiver.py .
USER app
ENV PYTHONUNBUFFERED=1
EXPOSE 8080
CMD ["python", "-u", "receiver.py"]
