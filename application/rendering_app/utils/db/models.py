import os
from peewee import *
from playhouse.postgres_ext import JSONField

from fastapi import status
from utils.exceptions.exceptions import DatabaseException
from utils.env_singleton import EnvSingleton


def create_client():
    return PostgresqlDatabase(
        EnvSingleton.postgres_db,
        user=EnvSingleton.postgres_user,
        password=EnvSingleton.postgres_password,
        host=EnvSingleton.postgres_host,
        port=EnvSingleton.postgres_port,
    )


class BaseModel(Model):
    id = PrimaryKeyField()

    class Meta:
        database = create_client()

class Model3D(BaseModel):
    name = CharField()
    user_id = IntegerField()


class Render(BaseModel):
    name = CharField()
    user_id = IntegerField()
    model = ForeignKeyField(Model3D, backref="renders")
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


class DatabaseORMConnection:

    __tables = [Model3D, Render]

    def __init__(self):
        self.db = None

    def connect(self, safe=False):
        try:
            self.db = create_client()
            self.db.connect()
            if not safe:
                self.db.drop_tables(self.__tables)
            self.db.create_tables(
                self.__tables,
                safe=safe,
            )
        except Exception as error:
            raise DatabaseException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                type="Database: Connection Error",
                error=error,
            )

    def disconnect(self):
        try:
            self.db.close()
        except Exception as error:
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
