FROM python:3.11

ENV PYTHONUNBUFFERED=1

RUN apt update -y && \
        apt upgrade -y && \
        apt install python3-pip -y

RUN pip3 install --upgrade pip setuptools && \
        pip3 install tox

WORKDIR /app

COPY ./ /app/

CMD ["python", "-m", "tox"]
