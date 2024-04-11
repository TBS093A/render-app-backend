class AbstractException(Exception):
    def __init__(self, status_code: int, type: str, error: Exception):
        self.status_code = status_code
        self.type = type
        self.details = str(error)

# Jenkins


class JenkinsException(AbstractException):
    pass


# Rendering


class RenderingException(AbstractException):
    pass


# Databse


class DatabaseException(AbstractException):
    pass


# File System


class FileSystemException(AbstractException):
    pass


# Session


class SessionException(AbstractException):
    pass
