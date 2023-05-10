from ...protos.nodes_master.metrics import (
    metrics_pb2,
    metrics_pb2_grpc
)

from ..abstract_servicer import (
    AbstractServicer
)


class MetricsMasterServicer(
    metrics_pb2_grpc.MetricsMasterServicer,
    AbstractServicer
):

    pb2_grpc_module = metrics_pb2_grpc

    def StreamNodeMetrics(self, request, context):
        """
            single_request-stream utilization metrics (Response Streaming):
               https://grpc.io/docs/languages/python/basics/#response-streaming-rpc 
        """
        while True:
            yield

    def GetNodeMetrics(self, request, context):
        """
            single_request-single_response utilization metrics (Simple RPC):
               https://grpc.io/docs/languages/python/basics/#simple-rpc
        """
        return
        

