import os
from peewee import *


db = = PostgresqlDatabase(
    'x-gpu-render-db',
    user=os.environ.get('POSTGRES_USERNAME'),
    password=os.environ.get('POSTGRES_PASSWORD'),
    host=os.environ.get('POSTGRES_HOST'),
    port=os.environ.get('POSTGRES_PORT')
)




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
