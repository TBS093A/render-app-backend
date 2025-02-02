import os
from peewee import *

from fastapi import status
from utils.exceptions.exceptions import DatabaseException
from utils.env_singleton import EnvSingleton


env = EnvSingleton()

def create_client():
    return PostgresqlDatabase(
        env.postgres_db,
        user=env.postgres_user,
        password=env.postgres_password,
        host=env.postgres_host,
        port=env.postgres_port,
    )


class BaseModel(Model):
    id = PrimaryKeyField()

    class Meta:
        database = create_client()


class User(BaseModel):
    email = CharField(unique=True)
    password = CharField()


class Model3D(BaseModel):
    name = CharField()
    user = ForeignKeyField(User, backref="models_3d")


class Render(BaseModel):
    name = CharField()
    user = ForeignKeyField(User, backref="renders")
    model = ForeignKeyField(Model3D, backref="renders")
    frame_start = IntegerField()
    frame_end = IntegerField()
    frame_jump = IntegerField()
    status = CharField()


class ModelAI(BaseModel):
    name = CharField()
    user = ForeignKeyField(User, backref="models_ai")
    git_url = CharField()
    used_device = CharField() # GPU / NPU / TPU
    training_type = CharField() # 'supervised', 'unsupervised', 'reinforcement', 'transfer', 'deep'
    status = CharField()


class DatabaseORMConnection:

    __tables = [User, Model3D, Render, ModelAI]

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
