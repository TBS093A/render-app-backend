import os
import shutil
import zipfile

from peewee import DoesNotExist
from fastapi import status
from utils.exceptions.exceptions import DatabaseException, FileSystemException


class AbstractCRUD:
    model = None

    @classmethod
    def create(cls, **kwargs):
        return cls.model.create(**kwargs)

       @classmethod
    def read_all_by_user_id(cls, user_id, page_number=1, records_per_page=10):
        skip = (page_number - 1) * records_per_page
        query = cls.model.select().where(cls.model.user_id == user_id).paginate(page_number, records_per_page)
        records = list(query)
        total_count = cls.model.select().where(cls.model.user_id == user_id).count()
        return records, total_count

    @classmethod
    def read_all(cls, page_number=1, records_per_page=10):
        skip = (page_number - 1) * records_per_page
        query = cls.model.select().paginate(page_number, records_per_page)
        records = list(query)
        total_count = cls.model.select().count()
        return records, total_count

    @classmethod
    def read(cls, record_id):
        try:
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
    base_directory = ''

    @classmethod
    def create_directory(cls, user_id, item_id):
        try:
            directory_path = os.path.join(cls.base_directory, str(user_id), str(item_id))
            os.makedirs(directory_path, exist_ok=True)
            return directory_path
        except Exception as error:
            raise FileSystemException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                type="Create Directory: Error At Creating Directory",
                error=error
            )

    @classmethod
    def upload_file(cls, user_id, item_id, file_name, file_content):
        try:
            cls.create_directory(user_id, item_id)
            file_path = os.path.join(directory_path, file_name)
            with open(file_path, 'wb') as file:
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
    def download_file(cls, user_id, item_id):
        # Assuming file_path is a full path to the file
        try:
            file_path = os.path.join(cls.base_directory, str(user_id), str(item_id))
            if os.path.exists(file_path):
                return open(file_path, 'rb')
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
            directory_path = os.path.join(cls.base_directory, str(user_id), str(item_id))
            if os.path.exists(directory_path):
                zip_path = f"{directory_path}.zip"
                with zipfile.ZipFile(zip_path, 'w') as zipf:
                    for root, dirs, files in os.walk(directory_path):
                        for file in files:
                            zipf.write(os.path.join(root, file)
                            os.path.relpath(os.path.join(root, file)
                            os.path.join(directory_path, '..')))
                return open(zip_path, 'rb')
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
    def update_file(cls, user_id, item_id, new_content):
        try:
            file_path = os.path.join(cls.base_directory, str(user_id), str(item_id))
            if os.path.exists(file_path):
                with open(file_path, 'wb') as file:
                    file.write(new_content)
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
            file_path = os.path.join(cls.base_directory, str(user_id), str(item_id))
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


