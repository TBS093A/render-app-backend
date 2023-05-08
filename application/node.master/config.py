from pydantic import BaseSettings


class GeneralSettings(BaseSettings):

    app_name: str = "Render App Backend - Master Node 000"
    app_port: str = "9090"
    master_nodes_dns: list[str] = []
    db_engine_nodes_dns: list[str] = []
    worker_nodes_dns: list[str] = []

    def to_dict(self) -> dict:
        return self.__dict__


class SecurityAuthSettings(BaseSettings):

    secret_key: str = ""
    algorithm: str = "HS256"
    access_token_expire_minites = 30
    allow_register: bool = True


class SecurityCORSSettings(BaseSettings):
    
    allow_origins: list[str] = ["*"]
    allow_methods: list[str] = ["*"]
    allow_headers: list[str] = ["*"]


class PaginationSettings(BaseSettings):

    elements_per_page: int = 50


general_settings = GeneralSettings()
security_auth_settings = SecurityAuthSettings()
security_cors_settings = SecurityCORSSettings()
pagination_settings = PaginationSettings()

