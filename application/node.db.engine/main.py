from concurrent import futures
import logging

import grpc
from prisma import Prisma

from grpc_servicers.nodes_master import (
    metrics as metrics_master,
    models as models_master,
    renders as renders_master,
    users as users_master
)

from grpc_servicers.nodes_worker import (
    renders as renders_worker
)


class Server:

    def __init__(
        self, 
        max_workers: int = 10, 
        shared_port: int = 50051,
        grpc_servicers: list = [
            metrics_master.MetricsMasterServicer,
            models_master.ModelsMasterServicer,
            renders_master.RendersMasterServicer,
            users_master.UserServicer,
            renders_worker.RendersWorkerServicer,
        ]
    ) -> None:
        self.server = grpc.server(
            futures.ThreadPoolExecutor(
                max_workers=max_workers
            )
        )
        self.insecure_shared_port = shared_port
        self.__map_greeter_servicers(
            grpc_servicers=grpc_servicers
        )
        self.db = self.__register_db_client_instance()
        self.__run_server()

    def __map_greeter_servicers(self, grpc_servicers: list):
        greeter_servicer_object = None
        for greeter_servicer_class in grpc_servicers:
            greeter_servicer_object = greeter_servicer_class()
            greeter_servicer_object.add_GreeterServicer_to_server(
                self.server
            )
    
    def __register_db_client_instance(self) -> Prisma:
        """
            source: https://prisma-client-py.readthedocs.io/en/stable/reference/model-actions/
        """
        return Prisma(
            auto_register=True
        )
    
    def __run_server_insecure(self):
        self.server.add_insecure_port(
            f'[::]:{ self.insecure_shared_port }'
        ) 
        self.server.start()
        self.server.wait_for_termination()

    def __run_server_secure(self):
        pass


if __name__ == '__main__':
    logging.basicConfig()
    server = Server()
    
