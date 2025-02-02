from .abstract_process import AbstractProcess
from pydantic import BaseModel

from utils.db.models_crud import (
    Model3DCRUD,
)


# Serializers


class ModelInSerializer(BaseModel):
    name: str
    file: str


class ModelOutSerializer(BaseModel):
    id: int
    user_id: int
    name: str


class ModelResponseSerializer(BaseModel):
    status: int
    info: str
    data: ModelOutSerializer


# API


class GetRenderingModelsList(AbstractProcess):

    operation_name: str = "Get Rendering Models List"

    def invoke(self, user_id: int, token: str) -> str:
        return Model3DCRUD().read_all_by_user_id(
            user_id=user_id,
        )


class UploadRenderingModel(AbstractProcess):

    operation_name: str = "Upload New Rendering Model"

    def invoke(self, user_id, token: str, item: ModelInSerializer) -> str:
        model = Model3DCRUD().create(
            user_id=user_id,
            name=item.name,
        )
        return model


class UploadUpdateRenderingModelById(AbstractProcess):

    operation_name: str = "Upload Update Rendering Model"

    def invoke(self, user_id: int, token: str, model_id: str, item: ModelInSerializer) -> str:
        old_model = Model3DCRUD().read(
            record_id=model_id,
        )
        new_model = Model3DCRUD().update(
            record_id=model_id,
            name=item.name,
        )
        return new_model


class DeleteRenderingModelById(AbstractProcess):

    operation_name: str = "Delete Rendering Model"

    def invoke(self, user_id: int, token: str, model_id: str) -> str:
        model = Model3DCRUD().read(
            record_id=model_id,
        )
        removed_model = Model3DCRUD().delete(
            record_id=model_id,
        )
        return removed_model
