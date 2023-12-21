from abstract_crud import AbstractCRUD
from models import Model3D, Render


class Model3DCRUD(AbstractCRUD):
    model = Model3D


class RenderCRUD(AbstractCRUD):
    model = Render
