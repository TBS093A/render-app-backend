import os
from peewee import *

from utils.env_singleton import EnvSingleton


class Model3D(Model):
    name = CharField()
    user_id = IntegerField()

    class Meta:
        database = db


class Render(Model):
    name = CharField()
    user_id = IntegerField()
    model_id = IntegerField()
    parameters = JSONField(
        default = {
            "user_id": 0,
            "render_path": "",
            "callback_address": "",
            "render_type": "",
            "render_device": "",
            "transparent_background": False,
            "color_mode": "",
            "resolution": (0, 0),
            "custom_keyframe": 0,
            "custom_camera": 0,
        }
    )

    class Meta:
        database = db


class DatabaseORMConnection:

    __tables = [Model3D, Render]

    def __init__(self):
        self.db = None

    def connect(self):
        try:
            self.db = PostgresqlDatabase(
                EnvSingleton.postgres_db,
                user=EnvSingleton.postgres_user,
                password=EnvSingleton.postgres_password,
                host=EnvSingleton.postgres_host,
                port=EnvSingleton.postgres_port,
            )
            self.db.connect()
            self.db.create_tables(
                self.__tables,
                safe=True,
            )
        except OperationalError as error:
            raise DatabaseException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                type="Database: Connection Error",
                error=error,
            )

    def disconnect(self):
        try:
            self.db.close()
        except OperationalError as error:
            raise DatabaseException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                type="Database: Disconnection Error",
                error=error,
            )

    def __enter__(self):
        self.connect()
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.disconnect()
