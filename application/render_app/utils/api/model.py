from .abstract_process import AbstractProcess
from pydantic import BaseModel

from utils.db.models_crud import (
    Model3DCRUD,
    Model3DFileCRUD,
    Model3DFileMinioCRUD,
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


class FileModelSerializer(BaseModel):
    file: str


class FileModelResponseSerializer(BaseModel):
    status: int
    info: str
    data: FileModelSerializer


# API


class GetRenderingModelsList(AbstractProcess):

    operation_name: str = "Get Rendering Models List"

    def invoke(self, user_id: int, token: str) -> str:
        return Model3DCRUD().read_all_by_user_id(
            user_id=user_id,
        )


class DownloadRenderingModelById(AbstractProcess):

    operation_name: str = "Download Rendering Model By Id"

    def invoke(self, user_id: int, token: str, model_id: int) -> str:
        return Model3DFileCRUD().download_file(
            user_id=user_id,
            item_id=model_id,
        )


class UploadRenderingModel(AbstractProcess):

    operation_name: str = "Upload New Rendering Model"

    def invoke(self, user_id, token: str, item: ModelInSerializer) -> str:
        model = Model3DCRUD().create(
            user_id=user_id,
            name=item.name,
        )
        Model3DFileCRUD().upload_file(
            user_id=user_id,
            item_id=model.id,
            file_name=item.name,
            file_content=item.file,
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
        Model3DFileCRUD().update_file(
            user_id=user_id,
            item_id=model.id,
            old_file_name=old_model.name,
            new_file_name=new_model.name,
            new_content=item.file,
        )
        return new_model


class DeleteRenderingModelById(AbstractProcess):

    operation_name: str = "Delete Rendering Model"

    def invoke(self, user_id: int, token: str, model_id: str) -> str:
        model = Model3DCRUD().read(
            record_id=model_id,
        )
        Model3DFileCRUD().delete_file(
            user_id=model.user_id,
            item_id=model_id,
        )
        removed_model = Model3DCRUD().delete(
            record_id=model_id,
        )
        return removed_model
