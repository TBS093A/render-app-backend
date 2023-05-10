from google.protobuf import descriptor as _descriptor
from google.protobuf import message as _message
from typing import ClassVar as _ClassVar, Optional as _Optional

DESCRIPTOR: _descriptor.FileDescriptor

class EmptyRequest(_message.Message):
    __slots__ = []
    def __init__(self) -> None: ...

class Utilization(_message.Message):
    __slots__ = ["CPU", "DISK", "RAM"]
    CPU: float
    CPU_FIELD_NUMBER: _ClassVar[int]
    DISK: float
    DISK_FIELD_NUMBER: _ClassVar[int]
    RAM: float
    RAM_FIELD_NUMBER: _ClassVar[int]
    def __init__(self, CPU: _Optional[float] = ..., RAM: _Optional[float] = ..., DISK: _Optional[float] = ...) -> None: ...
