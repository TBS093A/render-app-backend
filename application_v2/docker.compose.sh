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

# Start OpenLDAP
docker run -d \
  --name openldap \
  --network "${NETWORK_NAME}" \
  -p 389:389 \
  -e LDAP_ORGANISATION="Example, Inc." \
  -e LDAP_DOMAIN="example.com" \
  -e LDAP_ADMIN_PASSWORD="${OPENLDAP_BIND_PASSWORD}" \
  -e LDAP_REMOVE_CONFIG_AFTER_SETUP=false \
  -e LDAP_ALLOW_ANON_BINDING=false \
  -v ./ldap.settings.ldif:/container/service/slapd/assets/config/ldap.settings.ldif:rw \
  -v ./ldap.update.acl.ldif:/container/service/slapd/assets/config/ldap.update.acl.ldif:rw \
  -v ./ldap.add.admin.access.ldif:/container/service/slapd/assets/config/ldap.add.admin.access.ldif:rw \
  osixia/openldap:1.5.0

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
