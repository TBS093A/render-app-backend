

class TasksProgressUtils:

    def __init__(self, nodes_addresses: list[str]):
        self.nodes_addresses = nodes_addresses

    async def get_nodes_tasks_progress(self):
        i = 0
        for node in self.node_addresses:
            # get tasks progress info via gRPC
            i = i + 1
            yield {
                f"node_{ i }": [
                    {
                        "name": "task_000",
                        "type": "single_set",
                        "params": { "p1": "v1" },
                        "init_date": "dd:MM:yyyy hh:mm",
                        "user_id": 1,
                        "progress": 40.23,
                    },
                    {
                        "name": "task_001",
                        "type": "single_set",
                        "params": { "p1": "v1" },
                        "init_date": "dd:MM:yyyy hh:mm",
                        "user_id": 0,
                        "progress": 80.24,
                    },
                    {
                        "name": "task_002",
                        "type": "single_set",
                        "params": { "p1": "v1" },
                        "init_date": "dd:MM:yyyy hh:mm",
                        "user_id": 2,
                        "progress": 10.50,
                    },
                ]
            }
    
    async def get_nodes_tasks_progres_once(self):
        nodes_tasks_progress = {}
        i = 0
        for node in self.nodes_addresses:
            # get utilization info via gRPC
            i = i + 1
            node_tasks_progress = {
                f"node_{ i }": [
                    {
                        "name": "task_000",
                        "type": "single_set",
                        "params": { "p1": "v1" },
                        "init_date": "dd:MM:yyyy hh:mm",
                        "user_id": 1,
                        "progress": 40.23,
                    },
                    {
                        "name": "task_001",
                        "type": "single_set",
                        "params": { "p1": "v1" },
                        "init_date": "dd:MM:yyyy hh:mm",
                        "user_id": 0,
                        "progress": 80.24,
                    },
                    {
                        "name": "task_002",
                        "type": "single_set",
                        "params": { "p1": "v1" },
                        "init_date": "dd:MM:yyyy hh:mm",
                        "user_id": 2,
                        "progress": 10.50,
                    },
                ]
            }
            nodes_tasks_progress = { **node_tasks_progress }
        return nodes_tasks_progress
