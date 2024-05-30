import os


class EnvSingleton:

    backend_url = os.environ.get("USED_ADDRESS", default="https://x-gpu.net")

    jenkins_url = os.environ.get("JENKINS_URL", default="https://jenkins.00x097.com")
    jenkins_user = os.environ.get("JENKINS_USER", default="tbs093a")
    jenkins_universal_distro_gpu_pipeline_token = os.environ.get("JENKINS_UNIVERSAL_DISTRO_GPU_PIPELINE_TOKEN", default="")
    jenkins_k8s_pod_cpu_pipeline_token = os.environ.get("JENKINS_K8S_POD_CPU_PIPELINE_TOKEN", default="")


    base_static_dir = os.path.dirname(os.path.abspath(__file__)).replace(
        f"utils/{__file__}", "app.static"
    )

    minio_url = os.environ.get("MINIO_URL", default="")
    minio_access_key = os.environ.get("MINIO_ACCESS_KEY", default="")
    minio_secret_key = os.environ.get("MINIO_SECRET_KEY", default="")
    minio_secure = os.environ.get("MINIO_SECURE", default=False)

    postgres_host = os.environ.get("POSTGRES_HOST", default="0.0.0.0")
    postgres_port = os.environ.get("POSTGRES_PORT", default="5432")
    postgres_user = os.environ.get("POSTGRES_USER", default="xgpu_user")
    postgres_password = os.environ.get("POSTGRES_PASSWORD", default="xgpu_user")
    postgres_db = os.environ.get("POSTGRES_DATABASE", default="xgpu_database")
