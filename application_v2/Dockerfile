# Use a lightweight Python image
FROM python:3.10-slim

# Create and set the working directory
WORKDIR /app

# Install tox
RUN pip install --no-cache-dir tox

# Copy application code into the container
COPY . .

# By default, run tox when the container starts
CMD ["tox"]