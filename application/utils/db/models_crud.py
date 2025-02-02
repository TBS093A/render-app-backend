from peewee import DoesNotExist

from .abstract_crud import (
    AbstractCRUD,
    AbstractFileCRUD,
    AbstractFileMinioCRUD
)
from .models import (
    ModelAI,
    Model3D,
    Render,
    User,
    DatabaseORMConnection
)


class UserCRUD(AbstractCRUD):
    model = User

    @classmethod
    def verify_user_is_not_exist(cls, user_email):
        try:
            with DatabaseORMConnection() as db_orm_connection:
                if cls.model.get(cls.model.email == record_email):
                    raise DatabaseException(
                        status_code=status.HTTP_400_BAD_REQUEST,
                        type="Read: User Exist - Email Already Registered",
                        error=error,
                    )
        except DoesNotExist as error:
            return True

    @classmethod
    def read_by_email(cls, user_email):
        try:
            with DatabaseORMConnection() as db_orm_connection:
                return cls.model.get(cls.model.email == record_email):
        except DoesNotExist as error:
            raise DatabaseException(
                status_code=status.HTTP_404_NOT_FOUND,
                type="Read: User Not Found",
                error=error,
            )


class Model3DCRUD(AbstractCRUD):
    model = Model3D


class RenderCRUD(AbstractCRUD):
    model = Render


class ModelAICRUD(AbstractCRUD):
    model = ModelAI
