from .abstract_crud import AbstractCRUD, AbstractFileCRUD, AbstractFileMinioCRUD
from .models import Model3D, Render


class Model3DCRUD(AbstractCRUD):
    model = Model3D


class RenderCRUD(AbstractCRUD):
    model = Render


class Model3DFileCRUD(AbstractFileCRUD):
    base_directory = 'models'

    @classmethod
    def create_directory(cls, user_id, model_id):
        return super().create_directory(user_id, model_id)

class RenderFileCRUD(AbstractFileCRUD):
    base_directory = 'renders'

    @classmethod
    def create_directory(cls, user_id, render_id):
        return super().create_directory(user_id, render_id)


class Model3DFileMinioCRUD(AbstractFileMinioCRUD):
    bucket_name = 'models'


class RenderFileMinioCRUD(AbstractFileMinioCRUD):
    bucket_name = 'renders'

