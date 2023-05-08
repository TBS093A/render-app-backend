

class MeticsUtils:

    def __init__(self, nodes_addresses: list[str]):
        self.nodes_addresses = nodes_addresses

    async def get_nodes_metrics_via_ws(self):
        i = 0
        for node in self.nodes_addresses:
            # get utilization info via gRPC
            i = i + 1
            yield {
                f"node_{ i }": {
                    "CPU": 20.45,
                    "RAM": 30.87,
                    "GPU": 70.43,
                    "DISK": 10.00,
                }
            }

    async def get_nodes_metrics_once(self):
        nodes_metrics = {}
        i = 0
        for node in self.nodes_addresses:
            # get utilization info via gRPC
            i = i + 1
            node_metrics = {
                f"node_{ i }": {
                    "CPU": 20.45,
                    "RAM": 30.87,
                    "GPU": 70.43,
                    "DISK": 10.00,
                }
            }
            nodes_metrics = { **node_metrics }
        return nodes_metrics

    def get_locally_metrics(self):
        # return utilization status (DISK / CPU / GPU / RAM) from app host
        return {
            "CPU": 20.45,
            "RAM": 30.87,
            "GPU": 70.43,
            "DISK": 10.00,
        }
        
