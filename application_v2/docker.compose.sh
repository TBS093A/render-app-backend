#!/usr/bin/env bash

set -e  # Exit immediately if a command exits with a non-zero status

# Optional: Create a network so containers can talk by name
NETWORK_NAME="render_net"
docker network create "${NETWORK_NAME}" || true

# Start PostgreSQL
docker run -d \
  --name postgres \
  --network "${NETWORK_NAME}" \
  -p 5432:5432 \
  -e POSTGRES_USER="${POSTGRESQL_USERNAME}" \
  -e POSTGRES_PASSWORD="${POSTGRESQL_PASSWORD}" \
  -e POSTGRES_DB="${POSTGRESQL_DB_NAME}" \
  postgres:13

# Start MongoDB
docker run -d \
  --name mongo \
  --network "${NETWORK_NAME}" \
  -p 27017:27017 \
  mongo:4.4

# Start Redis
docker run -d \
  --name redis \
  --network "${NETWORK_NAME}" \
  -p 6379:6379 \
  redis:7

# Start MinIO
docker run -d \
  --name minio \
  --network "${NETWORK_NAME}" \
  -p 9000:9000 \
  -p 9001:9001 \
  -e MINIO_ROOT_USER="${MINIO_ADMIN_ACCESS_KEY}" \
  -e MINIO_ROOT_PASSWORD="${MINIO_ADMIN_SECRET_KEY}" \
  minio/minio server /data --console-address ":9001"

python3 -m tox

# Build the Python/Tox application image (from local Dockerfile in current dir)
#docker build -t render_app_backend .

# Run your Python/Tox app container
#docker run -d \
#  --name render_app_backend \
#  --network "${NETWORK_NAME}" \
#  -e POSTGRESQL_URL="postgresql://${POSTGRESQL_USERNAME}:${POSTGRESQL_PASSWORD}@postgres/${POSTGRESQL_DB_NAME}" \
#  -e MONGODB_URL="mongodb://mongo/${MONGODB_DB_NAME}" \
#  -e OPENLDAP_URL="ldap://openldap" \
#  -e OPENLDAP_BIND_DN="${OPENLDAP_BIND_DN}" \
#  -e OPENLDAP_BIND_PASSWORD="${OPENLDAP_BIND_PASSWORD}" \
#  -e JENKINS_URL_REDNER_JOB_ENDPOINT_PIPELINE="${JENKINS_URL_REDNER_JOB_ENDPOINT_PIPELINE}" \
#  render_app_backend
