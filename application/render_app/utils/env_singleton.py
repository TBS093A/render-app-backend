import os


class EnvSingleton:
    _instance = None

    def __new__(cls):
        if cls._instance is None:

            cls._instance = super(EnvSingleton, cls).__new__(cls)

            cls.secret_key = os.getenv("SECRET_KEY". default="")
            cls.csrf_secret_key = os.getenv("CSRF_KEY". default="")

            cls.jenkins_url = os.getenv("JENKINS_URL". default="https://jenkins.00x097.com")
            cls.jenkins_user = os.getenv("JENKINS_USER", default="tbs093a")
            cls.jenkins_universal_distro_gpu_pipeline_token = os.getenv("JENKINS_PIPELINE_TOKEN", default="")

            cls.minio_url = os.environ.get("MINIO_URL", default="")
            cls.minio_access_key = os.environ.get("MINIO_ACCESS_KEY", default="")
            cls.minio_secret_key = os.environ.get("MINIO_SECRET_KEY", default="")
            cls.minio_secure = os.environ.get("MINIO_SECURE", default=False)

            cls.postgres_host = os.environ.get("POSTGRES_HOST", default="postgresql.default.svc.cluster.local")
            cls.postgres_port = os.environ.get("POSTGRES_PORT", default="5432")
            cls.postgres_user = os.environ.get("POSTGRES_USER", default="xgpu_user")
            cls.postgres_password = os.environ.get("POSTGRES_PASSWORD", default="")
            cls.postgres_db = os.environ.get("POSTGRES_DATABASE", default="xgpu_database")

            cls.database_url = f"postgresql://{cls.postgres_user}:{cls.postgres_password}@{cls.postgres_host}:{cls.postgres_port}/{cls.postgres_db}"

            cls.redis_url = os.getenv("REDIS_URL", default="redis-xgpu.default.svc.cluster.local")

            cls.backend_url = os.environ.get("ADDRESS", default="https://backend.xgpu.site")

            cls.base_static_dir = os.path.dirname(os.path.abspath(__file__)).replace(
                f"utils/{__file__}", "app.static"
            )
        return cls._instance

