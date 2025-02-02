import os
import shutil
import zipfile

from minio import Minio
from minio.error import S3Error

from peewee import DoesNotExist
from fastapi import status
from utils.exceptions.exceptions import DatabaseException, FileSystemException

from utils.env_singleton import EnvSingleton
from utils.db.models import DatabaseORMConnection


class AbstractCRUD:

    model = None

    @classmethod
    def create(cls, **kwargs):
        with DatabaseORMConnection() as db_orm_connection:
            return cls.model.create(**kwargs)

    @classmethod
    def read_all_by_user_id(cls, user_id, page_number=1, records_per_page=10):
        with DatabaseORMConnection() as db_orm_connection:
            skip = (page_number - 1) * records_per_page
            query = (
                cls.model.select()
                .where(cls.model.user_id == user_id)
                .paginate(page_number, records_per_page)
            )
            records = list(query)
            total_count = (
                cls.model.select().where(cls.model.user_id == user_id).count()
            )
            return records, total_count

    @classmethod
    def read_all(cls, page_number=1, records_per_page=10):
        with DatabaseORMConnection() as db_orm_connection:
            skip = (page_number - 1) * records_per_page
            query = cls.model.select().paginate(page_number, records_per_page)
            records = list(query)
            total_count = cls.model.select().count()
            return records, total_count

    @classmethod
    def read(cls, record_id):
        try:
            with DatabaseORMConnection() as db_orm_connection:
                return cls.model.get(cls.model.id == record_id)
        except DoesNotExist as error:
            raise DatabaseException(
                status_code=status.HTTP_404_NOT_FOUND,
                type="Read: Record Not Found",
                error=error,
            )

    @classmethod
    def update(cls, record_id, **kwargs):
        try:
            with DatabaseORMConnection() as db_orm_connection:
                record = cls.model.get(cls.model.id == record_id)
                for key, value in kwargs.items():
                    if hasattr(record, key):
                        setattr(record, key, value)
                record.save()
                return record
        except DoesNotExist as error:
            raise DatabaseException(
                status_code=status.HTTP_404_NOT_FOUND,
                type="Update: Record Not Found",
                error=error,
            )

    @classmethod
    def delete(cls, record_id):
        try:
            with DatabaseORMConnection() as db_orm_connection:
                record = cls.model.get(cls.model.id == record_id)
                record.delete_instance()
                return True
        except DoesNotExist as error:
            raise DatabaseException(
                status_code=status.HTTP_404_NOT_FOUND,
                type="Delete: Record Not Found",
                error=error,
            )


class AbstractFileCRUD:

    __absolute_dir = EnvSingleton.base_static_dir

    base_directory = ""

    @classmethod
    def create_directory(cls, user_id, item_id):
        try:
            directory_path = os.path.join(
                cls.__absolute_dir,
                cls.base_directory,
                str(user_id),
                str(item_id),
            )
            os.makedirs(directory_path, exist_ok=True)
            return directory_path
        except Exception as error:
            raise FileSystemException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                type="Create Directory: Error At Creating Directory",
                error=error,
            )

    @classmethod
    def upload_file(cls, user_id, item_id, file_name, file_content):
        try:
            directory_path = cls.create_directory(user_id, item_id)
            file_path = os.path.join(directory_path, file_name)
            with open(file_path, "wb") as file:
                file.write(file_content)
            return file_path
        except FileSystemException as error:
            raise error
        except Exception as error:
            raise FileSystemException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                type="Upload File: Error At Uploading File",
                error=error,
            )

    @classmethod
    def download_file(cls, user_id, item_id, file_name):
        try:
            file_path = os.path.join(
                cls.__absolute_dir,
                cls.base_directory,
                str(user_id),
                str(item_id),
                file_name,
            )
            if os.path.exists(file_path):
                return open(file_path, "rb")
            else:
                raise FileSystemException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    type="Download File: File Not Found",
                    error=error,
                )
        except FileSystemException as error:
            raise error
        except Exception as error:
            raise FileSystemException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                type="Download File: Error At Accessing File",
                error=error,
            )

    @classmethod
    def download_directory_as_zip(cls, user_id, item_id):
        try:
            directory_path = os.path.join(
                cls.__absolute_dir,
                cls.base_directory,
                str(user_id),
                str(item_id),
            )
            if os.path.exists(directory_path):
                zip_path = os.path.join(
                    directory_path, f"{cls.base_directory}.zip"
                )
                if os.path.exists(zip_path):
                    os.remove(zip_path)
                with zipfile.ZipFile(zip_path, "w") as zipf:
                    for root, dirs, files in os.walk(directory_path):
                        for file in files:
                            zipf.write(
                                os.path.join(root, file),
                                os.path.relpath(
                                    os.path.join(root, file),
                                    os.path.join(directory_path, ".."),
                                ),
                            )
                return open(zip_path, "rb")
            else:
                raise FileSystemException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    type="Download ZIP: File Not Found",
                    error=error,
                )
        except FileSystemException as error:
            raise error
        except Exception as error:
            raise FileSystemException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                type="Download ZIP: Error at Archiving Data",
                error=error,
            )

    @classmethod
    def update_file(
        cls, user_id, item_id, old_file_name, new_file_name, new_content
    ):
        try:
            old_file_path = os.path.join(
                cls.__absolute_dir,
                cls.base_directory,
                str(user_id),
                str(item_id),
                old_file_name,
            )
            new_file_path = os.path.join(
                cls.__absolute_dir,
                cls.base_directory,
                str(user_id),
                str(item_id),
                new_file_name,
            )
            if os.path.exists(old_file_path):
                with open(old_file_path, "wb") as file:
                    file.write(new_content)
                os.rename(old_file_path, new_file_path)
                return True
            else:
                raise FileSystemException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    type="Update File: File Not Found",
                    error=error,
                )
        except FileSystemException as error:
            raise error
        except Exception as error:
            raise FileSystemException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                type="Update File: Error At Updating Data",
                error=error,
            )

    @classmethod
    def delete_file(cls, user_id, item_id):
        try:
            file_path = os.path.join(
                cls.__absolute_dir,
                cls.base_directory,
                str(user_id),
                str(item_id),
            )
            if os.path.exists(file_path):
                os.remove(file_path)
                return True
            else:
                raise FileSystemException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    type="Delete File: File Not Found",
                    error=error,
                )
        except FileSystemException as error:
            raise error
        except Exception as error:
            raise FileSystemException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                type="Delete File: Error At Deleting Data",
                error=error,
            )


class AbstractFileMinioCRUD:

    bucket_name = ""

    def __init__(self, minio_client):
        self.minio_client = Minio(
            EnvSingleton.minio_url,
            access_key=EnvSingleton.minio_access_key,
            secret_key=EnvSingleton.minio_secret_key,
            secure=EnvSingleton.minio_secure,
        )

    @classmethod
    def upload_file(cls, user_id, item_id, file_name, file_content):
        try:
            object_name = f"{user_id}/{item_id}/{file_name}"
            cls.minio_client.put_object(
                cls.bucket_name,
                object_name,
                file_content,
                length=len(file_content),
            )
            return object_name
        except S3Error as error:
            raise FileSystemException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                type="Upload File: Error At Uploading File",
                error=error,
            )

    @classmethod
    def download_file(cls, object_name):
        try:
            return cls.minio_client.get_object(cls.bucket_name, object_name)
        except S3Error as error:
            raise FileSystemException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                type="Download File: Error At Accessing File",
                error=error,
            )

    @classmethod
    def delete_file(cls, object_name):
        try:
            cls.minio_client.remove_object(cls.bucket_name, object_name)
            return True
        except S3Error as error:
            raise FileSystemException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                type="Delete File: Error At Deleting Data",
                error=error,
            )
