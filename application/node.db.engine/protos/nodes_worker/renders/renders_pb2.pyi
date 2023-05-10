from google.protobuf.internal import containers as _containers
from google.protobuf import descriptor as _descriptor
from google.protobuf import message as _message
from typing import ClassVar as _ClassVar, Iterable as _Iterable, Mapping as _Mapping, Optional as _Optional, Union as _Union

DESCRIPTOR: _descriptor.FileDescriptor

class CreateRenderReply(_message.Message):
    __slots__ = ["render"]
    RENDER_FIELD_NUMBER: _ClassVar[int]
    render: InitRenderWithoutPath
    def __init__(self, render: _Optional[_Union[InitRenderWithoutPath, _Mapping]] = ...) -> None: ...

class CreateRenderRequest(_message.Message):
    __slots__ = ["render"]
    RENDER_FIELD_NUMBER: _ClassVar[int]
    render: InitRender
    def __init__(self, render: _Optional[_Union[InitRender, _Mapping]] = ...) -> None: ...

class InitRender(_message.Message):
    __slots__ = ["name", "params", "path_to_renders", "type", "user_id"]
    class ParamsEntry(_message.Message):
        __slots__ = ["key", "value"]
        KEY_FIELD_NUMBER: _ClassVar[int]
        VALUE_FIELD_NUMBER: _ClassVar[int]
        key: str
        value: str
        def __init__(self, key: _Optional[str] = ..., value: _Optional[str] = ...) -> None: ...
    NAME_FIELD_NUMBER: _ClassVar[int]
    PARAMS_FIELD_NUMBER: _ClassVar[int]
    PATH_TO_RENDERS_FIELD_NUMBER: _ClassVar[int]
    TYPE_FIELD_NUMBER: _ClassVar[int]
    USER_ID_FIELD_NUMBER: _ClassVar[int]
    name: str
    params: _containers.ScalarMap[str, str]
    path_to_renders: str
    type: str
    user_id: int
    def __init__(self, name: _Optional[str] = ..., type: _Optional[str] = ..., params: _Optional[_Mapping[str, str]] = ..., user_id: _Optional[int] = ..., path_to_renders: _Optional[str] = ...) -> None: ...

class InitRenderWithoutPath(_message.Message):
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
    def __init__(self, id: _Optional[int] = ..., name: _Optional[str] = ..., type: _Optional[str] = ..., params: _Optional[_Mapping[str, str]] = ..., user_id: _Optional[int] = ...) -> None: ...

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

class SetTasksProgressListReply(_message.Message):
    __slots__ = []
    def __init__(self) -> None: ...

class SetTasksProgressListRequest(_message.Message):
    __slots__ = ["node_tasks"]
    NODE_TASKS_FIELD_NUMBER: _ClassVar[int]
    node_tasks: _containers.RepeatedCompositeFieldContainer[RenderTaskProgress]
    def __init__(self, node_tasks: _Optional[_Iterable[_Union[RenderTaskProgress, _Mapping]]] = ...) -> None: ...
