import os


class EnvSingleton:

    jenkins_url = os.environ["JENKINS_URL"]
    jenkins_user = os.environ["JENKINS_USER"]
    jenkins_token = os.environ["JENKINS_TOKEN"]

    base_static_dir = os.path.dirname(os.path.abspath(__file__)).replace(f"utils/{__file__}", "app.static")

    minio_url = os.environ["MINIO_URL"]
    minio_access_key = os.environ["MINIO_ACCESS_KEY"]
    minio_secret_key = os.environ["MINIO_SECRET_KEY"]
    minio_secure = os.environ["MINIO_SECURE"]

    postgres_host = os.environ["POSTGRES_HOST"]
    postgres_port = os.environ["POSTGRES_PORT"]
    postgres_user = os.environ["POSTGRES_USER"]
    postgres_password = os.environ["POSTGRES_PASSWORD"]
    postgres_db = os.environ["POSTGRES_DATABASE"]
