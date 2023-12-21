from peewee import DoesNotExist
from fastapi import status
from utils.exceptions.exceptions import DatabaseException


class AbstractCRUD:
    model = None

    @classmethod
    def create(cls, **kwargs):
        return cls.model.create(**kwargs)

    @classmethod
    def read_all(cls, page_number=1, records_per_page=10):
        skip = (page_number - 1) * records_per_page
        query = cls.model.select().paginate(page_number, records_per_page)
        records = list(query)
        return records, cls.model.select().count()

    @classmethod
    def read(cls, record_id):
        try:
            return cls.model.get(cls.model.id == record_id)
        except DoesNotExist as error:
            return DatabaseException(
                status_code=status.HTTP_404_NOT_FOUND,
                type="Read: Record Not Found",
                error=error,
            )

    @classmethod
    def update(cls, record_id, **kwargs):
        try:
            record = cls.model.get(cls.model.id == record_id)
            for key, value in kwargs.items():
                if hasattr(record, key):
                    setattr(record, key, value)
            record.save()
            return record
        except DoesNotExist as error:
            return DatabaseException(
                status_code=status.HTTP_404_NOT_FOUND,
                type="Update: Record Not Found",
                error=error,
            )

    @classmethod
    def delete(cls, record_id):
        try:
            record = cls.model.get(cls.model.id == record_id)
            record.delete_instance()
            return True
        except DoesNotExist as error:
            return DatabaseException(
                status_code=status.HTTP_404_NOT_FOUND,
                type="Delete: Record Not Found",
                error=error,
            )
