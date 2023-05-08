# try to use this:
# https://docs.linuxserver.io/images/docker-blender
# https://hub.docker.com/r/linuxserver/blender
FROM 00x097/blender:2.91

ENV PYTHONUNBUFFERED=1

RUN apt-get update
    
RUN apt-get install python3.9 python3-pip -y \
    && pip3 install --upgrade pip setuptools

COPY asound.conf /etc/asound.conf

WORKDIR /app
COPY . /app/

RUN ./packages.sh

RUN python3 manage.py collectstatic --no-input

RUN python3 manage.py makemigrations --no-input \
    && python3 manage.py migrate --no-input

# RUN ln -s /app/effects /app/static

CMD ["daphne", "-b", "0.0.0.0", "-p", "9090", "work.asgi:application"]
