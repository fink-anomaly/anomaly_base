FROM python:3.10-bookworm

WORKDIR /app

RUN apt-get update \
    && apt-get install -y --no-install-recommends openjdk-17-jre-headless \
    && rm -rf /var/lib/apt/lists/*

ADD requirements.txt /app/requirements.txt

RUN pip install --upgrade pip

RUN pip install --no-cache-dir -r /app/requirements.txt

EXPOSE 443
EXPOSE 8080
EXPOSE 80

COPY ./ /app

RUN pip config --user set global.progress_bar off

CMD ["python", "main.py"]
