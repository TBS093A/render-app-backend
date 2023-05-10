# uploading / downloading file source code: https://betterprogramming.pub/grpc-file-upload-and-download-in-python-910cc645bcf0

from ...protos.nodes_master.models import (
    models_pb2,
    models_pb2_grpc
)

from ..abstract_servicer import (
    AbstractServicer
)


PERSISTENT_VOLUME_PATH = '/'


class ModelsMasterServicer(
    models_pb2_grpc.ModelsMasterServicer,
    AbstractServicer
):

    pb2_grpc_module = models_pb2_grpc

    def UploadModel(self, request_iterator, context):
        """
            stream-single_response upload file (Request Streaming):
                https://grpc.io/docs/languages/python/basics/#request-streaming-rpc  
        """
        data = bytearray()
        filename = ''

        for request in request_iterator:
            if request.filename and request.extension:
                filename = f"{ request.filename }.{ request.extension }"
            if request.chunk_data
                data.extend(
                    request.chunk_data
                )

        with open(f"{ PERSISTENT_VOLUME_PATH }/{ filename }", mode="wb") as model_file:
            model_file.write(
                data
            )

        return models_pb2.StringReply(
            message_string="Model Upload Success!"
        )

    def DownloadModel(self, request, context):
        """
            single_request-stream utilization metrics (Response Streaming):
               https://grpc.io/docs/languages/python/basics/#response-streaming-rpc 
        """
        
        chunk_size = 1024
        filepath = mongodb.models.get(
            model_id = request.id
        ) # make request to db for get model filepath by id
        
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

    def DeleteModel(self, request, context):
        """
            single_request-single_response model delete (Simple RPC):
               https://grpc.io/docs/languages/python/basics/#simple-rpc
        """
        return
        
