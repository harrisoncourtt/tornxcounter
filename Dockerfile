FROM python:3.12-slim
RUN pip install --no-cache-dir pillow
WORKDIR /app
COPY ticker.py template.png LiberationSans-Bold.ttf ./
ENV PYTHONUNBUFFERED=1 DATA_DIR=/data
VOLUME /data
EXPOSE 8000
CMD ["python", "ticker.py"]
