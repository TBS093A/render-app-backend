from utils.env_singleton import EnvSingleton


class AbstractKwargs:

    software = None

    images_callback_endpoint = f"{ EnvSingleton.backend_url }/pipeline/images"

    model_download_endpoint = f"{ EnvSingleton.backend_url }/model/download"

    error_callback_endpoint = f"{ EnvSingleton.backend_url }/pipeline/error"

    def to_dict(self):
        params = {}
        for param_name, param_value in self.__dict__.items():
            if param_value is not None:
                params[param_name] = param_value
        return params


class BlenderPipelineScriptKwargs(AbstractKwargs):

    software = "blender"

    def __init__(
        self,
        user_id: int,
        model_id: int,
        user_auth_token: str,
        file_name: str,
        render_name: str,
        render_device: str = None,
        transparent_background: bool = None,
        color_mode: str = None,
        resolution: tuple[int] = None,
        use_camera_by_id: int = None,
    ):
        # Required parameters -> model and user identification

        self.USER_ID = user_id
        self.MODEL_ID = model_id
        self.USER_AUTH_TOKEN = user_auth_token
        self.MODEL_NAME = file_name
        self.BLENDER_RENDER_NAME = render_name

        # Required parameters -> backend <-> pipeline communication

        self.IMAGES_CALLBACK_ENDPOINT = self.images_callback_endpoint
        self.MODEL_DOWNLOAD_ENDPOINT = self.model_download_endpoint
        self.ERROR_CALLBACK_ENDPOINT = self.error_callback_endpoint

        # Optional parameters -> for override blender file settings

        self.BLENDER_RENDER_DEVICE = render_device
        self.BLENDER_RENDER_TRANSPARENT_BACKGROUND = transparent_background
        self.BLENDER_RENDER_COLOR_MODE = color_mode
        if resolution != None:
            self.BLENDER_RENDER_RESOLUTION_X = resolution[0]
            self.BLENDER_RENDER_RESOLUTION_Y = resolution[1]
        self.BLENDER_RENDER_CUSTOM_CAMERA = use_camera_by_id
