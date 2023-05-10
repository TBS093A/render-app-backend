from google.protobuf.internal import containers as _containers
from google.protobuf import descriptor as _descriptor
from google.protobuf import message as _message
from typing import ClassVar as _ClassVar, Iterable as _Iterable, Mapping as _Mapping, Optional as _Optional, Union as _Union

DESCRIPTOR: _descriptor.FileDescriptor

class DeleteRenderReply(_message.Message):
    __slots__ = ["string_message"]
    STRING_MESSAGE_FIELD_NUMBER: _ClassVar[int]
    string_message: str
    def __init__(self, string_message: _Optional[str] = ...) -> None: ...

class DeleteRenderRequest(_message.Message):
    __slots__ = ["render_id"]
    RENDER_ID_FIELD_NUMBER: _ClassVar[int]
    render_id: int
    def __init__(self, render_id: _Optional[int] = ...) -> None: ...

class DownloadRenderByIdReply(_message.Message):
    __slots__ = ["chunk_data"]
    CHUNK_DATA_FIELD_NUMBER: _ClassVar[int]
    chunk_data: bytes
    def __init__(self, chunk_data: _Optional[bytes] = ...) -> None: ...

class DownloadRenderByIdRequest(_message.Message):
    __slots__ = ["render_id"]
    RENDER_ID_FIELD_NUMBER: _ClassVar[int]
    render_id: int
    def __init__(self, render_id: _Optional[int] = ...) -> None: ...

class GetAllReadyRendersListReply(_message.Message):
    __slots__ = ["renders"]
    RENDERS_FIELD_NUMBER: _ClassVar[int]
    renders: _containers.RepeatedCompositeFieldContainer[ReadyRender]
    def __init__(self, renders: _Optional[_Iterable[_Union[ReadyRender, _Mapping]]] = ...) -> None: ...

class GetAllReadyRendersListRequest(_message.Message):
    __slots__ = ["elements_per_page", "user_id"]
    ELEMENTS_PER_PAGE_FIELD_NUMBER: _ClassVar[int]
    USER_ID_FIELD_NUMBER: _ClassVar[int]
    elements_per_page: int
    user_id: int
    def __init__(self, elements_per_page: _Optional[int] = ..., user_id: _Optional[int] = ...) -> None: ...

class GetRenderByIdReply(_message.Message):
    __slots__ = ["render"]
    RENDER_FIELD_NUMBER: _ClassVar[int]
    render: ReadyRender
    def __init__(self, render: _Optional[_Union[ReadyRender, _Mapping]] = ...) -> None: ...

class GetRenderByIdRequest(_message.Message):
    __slots__ = ["render_id"]
    RENDER_ID_FIELD_NUMBER: _ClassVar[int]
    render_id: int
    def __init__(self, render_id: _Optional[int] = ...) -> None: ...

class GetTasksProgressListReply(_message.Message):
    __slots__ = ["node_tasks"]
    NODE_TASKS_FIELD_NUMBER: _ClassVar[int]
    node_tasks: _containers.RepeatedCompositeFieldContainer[RenderTaskProgress]
    def __init__(self, node_tasks: _Optional[_Iterable[_Union[RenderTaskProgress, _Mapping]]] = ...) -> None: ...

class GetTasksProgressListRequest(_message.Message):
    __slots__ = ["elements_per_page", "user_id"]
    ELEMENTS_PER_PAGE_FIELD_NUMBER: _ClassVar[int]
    USER_ID_FIELD_NUMBER: _ClassVar[int]
    elements_per_page: int
    user_id: int
    def __init__(self, elements_per_page: _Optional[int] = ..., user_id: _Optional[int] = ...) -> None: ...

class ReadyRender(_message.Message):
    __slots__ = ["id", "name", "params", "type", "user_id"]
    class ParamsEntry(_message.Message):
        __slots__ = ["key", "value"]
        KEY_FIELD_NUMBER: _ClassVar[int]
        VALUE_FIELD_NUMBER: _ClassVar[int]
        key: str
        value: str
        def __init__(self, key: _Optional[str] = ..., value: _Optional[str] = ...) -> None: ...
    ID_FIELD_NUMBER: _ClassVar[int]
    NAME_FIELD_NUMBER: _ClassVar[int]
    PARAMS_FIELD_NUMBER: _ClassVar[int]
    TYPE_FIELD_NUMBER: _ClassVar[int]
    USER_ID_FIELD_NUMBER: _ClassVar[int]
    id: int
    name: str
    params: _containers.ScalarMap[str, str]
    type: str
    user_id: int
    def __init__(self, id: _Optional[int] = ..., user_id: _Optional[int] = ..., name: _Optional[str] = ..., type: _Optional[str] = ..., params: _Optional[_Mapping[str, str]] = ...) -> None: ...

class RenderTaskProgress(_message.Message):
    __slots__ = ["name", "params", "progress", "type", "user_id"]
    class ParamsEntry(_message.Message):
        __slots__ = ["key", "value"]
        KEY_FIELD_NUMBER: _ClassVar[int]
        VALUE_FIELD_NUMBER: _ClassVar[int]
        key: str
        value: str
        def __init__(self, key: _Optional[str] = ..., value: _Optional[str] = ...) -> None: ...
    NAME_FIELD_NUMBER: _ClassVar[int]
    PARAMS_FIELD_NUMBER: _ClassVar[int]
    PROGRESS_FIELD_NUMBER: _ClassVar[int]
    TYPE_FIELD_NUMBER: _ClassVar[int]
    USER_ID_FIELD_NUMBER: _ClassVar[int]
    name: str
    params: _containers.ScalarMap[str, str]
    progress: float
    type: str
    user_id: int
    def __init__(self, name: _Optional[str] = ..., type: _Optional[str] = ..., params: _Optional[_Mapping[str, str]] = ..., user_id: _Optional[int] = ..., progress: _Optional[float] = ...) -> None: ...
