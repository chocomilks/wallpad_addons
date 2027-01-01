FROM docker.io/library/python:3.13-slim-bookworm

ENV PYTHONUNBUFFERED=1 LANG=C.UTF-8

COPY requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir -r /tmp/requirements.txt

COPY app /app
WORKDIR /

CMD ["python3", "-m", "app.main"]
