class AbstractServicer:

    pb2_grpc_module = None

    def add_GreeterServicer_to_server(self, server):
        pb2_grpc_module.addGreeterServicer_to_server(
           self.__class__(),
           server
        )
