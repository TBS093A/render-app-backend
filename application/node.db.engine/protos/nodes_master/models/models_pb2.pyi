from google.protobuf import descriptor as _descriptor
from google.protobuf import message as _message
from typing import ClassVar as _ClassVar, Optional as _Optional

DESCRIPTOR: _descriptor.FileDescriptor

class ByIdRequest(_message.Message):
    __slots__ = ["id"]
    ID_FIELD_NUMBER: _ClassVar[int]
    id: int
    def __init__(self, id: _Optional[int] = ...) -> None: ...

class FileMessage(_message.Message):
    __slots__ = ["chunk_data", "extension", "filename"]
    CHUNK_DATA_FIELD_NUMBER: _ClassVar[int]
    EXTENSION_FIELD_NUMBER: _ClassVar[int]
    FILENAME_FIELD_NUMBER: _ClassVar[int]
    chunk_data: bytes
    extension: str
    filename: str
    def __init__(self, filename: _Optional[str] = ..., extension: _Optional[str] = ..., chunk_data: _Optional[bytes] = ...) -> None: ...

class StringReply(_message.Message):
    __slots__ = ["message_string"]
    MESSAGE_STRING_FIELD_NUMBER: _ClassVar[int]
    message_string: str
    def __init__(self, message_string: _Optional[str] = ...) -> None: ...
