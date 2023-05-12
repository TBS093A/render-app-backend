# uploading / downloading file source code: https://betterprogramming.pub/grpc-file-upload-and-download-in-python-910cc645bcf0

from ...protos.nodes_master.renders import (
    renders_pb2,
    renders_pb2_grpc
)

from ..abstract_servicer import (
    AbstractServicer
)


PERSISTENT_VOLUME_PATH = '/'


class RendersMasterServicer(
    renders_pb2_grpc.RendersMasterServicer,
    AbstractServicer
):

    pb2_grpc_module = renders_pb2_grpc 

    def GetTasksProgressList(self, request, context):
        """
            single_request-stream rendering tasks progress (Response Streaming):
               https://grpc.io/docs/languages/python/basics/#response-streaming-rpc 
        """
        tasks = mongodb.render_tasks.get(
            elements_per_page=request.elements_per_page,
            user_id=request.user_id
        )
        while True:
            yield renders_pb2.RenderTaskProgress(
                name='',
                type='',
                init_at="",
                params={
                    'param1': 'value'
                },
                user_id=0,
                finished=True,
                progression=[
                    { 
                        "description": {
                            "at_time": "",
                            "error": None,
                            "warning": None,
                        }, 
                        "percent": 0.0 
                    },
                    { 
                        "description": {
                            "at_time": "",
                            "error": None,
                            "warning": None,
                        }, 
                        "percent": 10.0 
                    },
                    { 
                        "description": {
                            "at_time": "",
                            "error": "no enough space on volume",
                            "warning": None,
                        }, 
                        "percent": 20.0 
                    },
                ]
            )

    def GetAllReadyRendersList(self, request, context):
        """
            single_request-single_response model delete (Simple RPC):
               https://grpc.io/docs/languages/python/basics/#simple-rpc
        """
        response = mongodb.renders.get(
            elements_per_page=request.elements_per_page,
            user_id=request.user_id
        )
        return response

    def GetRendersById(self, request, context):
        """
            single_request-single_response model delete (Simple RPC):
               https://grpc.io/docs/languages/python/basics/#simple-rpc
        """
        return

    def DownloadRenderById(self, request, context):
        """
            single_request-stream download ready renders (Response Streaming):
               https://grpc.io/docs/languages/python/basics/#response-streaming-rpc 
        """
        
        chunk_size = 1024
        filepath = mongodb.renders.get(
            render_id = request.id
        ) # make request to db for get render filepath by id

        # make zip file from render images / materials set
        
        if os.path.exists(filepath):
            with open(filepath, mode="rb") as model_file:
                while True:
                    chunk = model_file.read(
                        chunk_size
                    )
                    if chunk:
                        yield models_pb2.FileMessage(
                            filename='', # complete downloaded file name
                            extension='', # complete downloaded file extension
                            chunk_data=chunk
                        )
                    else:
                        return

    def DeleteRender(self, request, context):
        """
            single_request-single_response model delete (Simple RPC):
               https://grpc.io/docs/languages/python/basics/#simple-rpc
        """
        return
