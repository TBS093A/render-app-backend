from fastapi import WebSocket

from ..functionality.utils.metrics import (
    MetricsUtils
)


class AbstractConsumer:

    async def abstract_nodes_metrics(
        websocket: Websocket,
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
