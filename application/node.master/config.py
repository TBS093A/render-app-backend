from pydantic import BaseSettings


class GeneralSettings(BaseSettings):

    app_name: str = "Render App Backend - Master Node 000"


class SecurityAuthSettings(BaseSettings):

    secret_key: str = ""
    algorithm: str = "HS256"
    access_token_expire_minites = 30
    allow_register: bool = True


general_settings = GeneralSettings()
security_auth_settings = SecurityAuthSettings()
