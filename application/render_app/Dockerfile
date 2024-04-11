FROM python:3.11

ENV PYTHONUNBUFFERED=1

RUN apt-get update
RUN apt-get install python3-pip -y
RUN pip3 install --upgrade pip setuptools
RUN pip3 install tox

WORKDIR /app

COPY ./ /app/

CMD ["python", "-m", "tox"]
