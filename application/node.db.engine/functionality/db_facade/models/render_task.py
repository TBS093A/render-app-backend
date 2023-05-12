from pydantic import BaseModel


class RenderTask(BaseModel):
    id: str
    name: str
    type: str
    user_id: int
    params: dict[str,str]

