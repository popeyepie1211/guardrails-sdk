from typing import Dict, List
from datetime import datetime, timedelta, UTC

from guardrail_ai.wdag.graph import WDAG
from guardrail_ai.config import HEARTBEAT_TIMEOUT_MINUTES

class HeartbeatMonitor:
    """
    Tracks successfully processed activity. Timeout does not establish an SDK crash.
    """

    def __init__(self, graph: WDAG, timeout_minutes: int = HEARTBEAT_TIMEOUT_MINUTES, *, clock=None) -> None:
        self.graph = graph
        self.timeout = timedelta(minutes=timeout_minutes)

        self.last_seen: Dict[str, datetime] = {}
        self.timed_out = set()
        self.clock = clock or (lambda: datetime.now(UTC))

    # -----------------------------
    # Update heartbeat
    # -----------------------------
    def ping(self, node_name: str) -> None:
        node = self.graph.get_node(node_name)
        self.last_seen[node_name] = self.clock()
        recovered = node_name in self.timed_out
        self.timed_out.discard(node_name)
        node.heartbeat = {"state": "recent", "last_seen": self.last_seen[node_name].isoformat(),
                          "transition": "recovered" if recovered else "observed"}
        if recovered:
            self.graph.propagate_impact(node)

    # -----------------------------
    # Check for zombie nodes
    # -----------------------------
    def check_timeouts(self) -> List[str]:
    
        now = self.clock()
        timed_out_nodes = []

        for node_name, node in self.graph.nodes.items():

            last_seen = self.last_seen.get(node_name)

        # ✅ FIX 1: Skip nodes never seen (grace period)
            if last_seen is None:
               continue

        # timeout check
            if now - last_seen > self.timeout:
                node.heartbeat = {"state": "timed_out", "last_seen": last_seen.isoformat(),
                                  "transition": "timed_out"}
                if node_name not in self.timed_out:
                    self.timed_out.add(node_name)
                    timed_out_nodes.append(node_name)

            

        if timed_out_nodes:
            self.graph.propagate_impact(self.graph.get_node(timed_out_nodes[0]))
        return timed_out_nodes
