from ...protos.nodes_worker.renders import (
    renders_pb2,
    renders_pb2_grpc
)

from ..abstract_servicer import (
    AbstractServicer
)


class RendersWorkerServicer(
    renders_pb2_grpc.RendersWorkerServicer,
    AbstractServicer
):

    pb2_grpc_module = renders_pb2_grpc

    def SetTasksProgressList(self, request_iterator, context):
        """
            stream-single_response for reporting tasks progress (Request Streaming):
                https://grpc.io/docs/languages/python/basics/#request-streaming-rpc  
        """
        for request in request_iterator:
            if (
                request.task_id and 
                request.node_name and 
                request.name and 
                request.type and
                request.init_at and
                request.params and
                request.user_id and
                request.finished and
                request.progression
            ):
                # save task progress to db
                pass
                
        return
 
    def CreateRender(self, request, context):
        """
            single_request-single_response model delete (Simple RPC):
               https://grpc.io/docs/languages/python/basics/#simple-rpc
        """
        result = mongodb.renders.create(
            name=request.name,
            type=request.type,
            params=request.params,
            user_id=request.user_id,
            path_to_renders=request.path_to_renders
        )

        return renders_pb2.StringReply(
            string_message=result
        )

