from fastapi import WebSocket

from ..functionality.utils.metrics import (
    MetricsUtils
)
from ..functionality.utils.tasks_progress import (
    TasksProgressUtils
)

from ..config import (
    general_settings
)


class AbstractConsumer:

    async def abstract_tasks_progress(
        websocket: WebSocket,
        nodes_addresses=general_settings.db_engine_dns
    ):
        await websocket.accept()

        nodes_tasks_progress = TasksProgressUtils(
            nodes_addresses=nodes_addresses
        )

        tasks_progress_json = {}

        while True:
            tasks_progress_json = {}
            await for node_tasks_progress in nodes_tasks_progress.get_nodes_tasks_progress():
                tasks_progress_json = {
                    **node_tasks_progress
                }
            await websocket.send_text(
                f"{ tasks_progress_json }"
            )

    async def abstract_nodes_metrics(
        websocket: WebSocket,
        nodes_addresses: list[str]
    ):
        await websocket.accept()
    
        nodes_metrics = MetricsUtils(
            nodes_addresses=nodes_addresses
        )
    
        metrics_json = {}
    
        while True:
            metrics_json = {}
            await for node_metrics in nodes_metrics.get_nodes_metrics_via_websocket(self):
                metrics_json = {
                    **node_metrics
                }
            await websocket.send_text(
                f"{ metrics_json }"
            )

abstract_consumer = AbstractConsumer()
