from typing import Dict, List



class Node:
    """
    Represents a WDAG vertex (stage in pipeline).
    Handles status, metrics, and dependency relationships.
    """

    VALID_STATUSES = {"green", "warning", "critical", "locked", "grey", "normal"}

    def __init__(self, name: str, owner: str) -> None:
        self.name = name
        self.owner = owner

        self.direct_status: str = "green"
        self.inherited_status: str = "green"
        self.assessment_complete = None
        self.heartbeat = {"state": "never_observed", "last_seen": None}
        self.metrics: Dict[str, Dict] = {}

        self.upstream: List["Node"] = []
        self.downstream: List["Node"] = []

        # history for persistence (used later if needed)
        self.status_history: List[str] = []

    # -----------------------------
    # Dependency Management
    # -----------------------------
    def add_downstream(self, node: "Node") -> None:
        # Prevent duplicate edges
        if node not in self.downstream:
            self.downstream.append(node)
        if self not in node.upstream:
            node.upstream.append(self)

    # -----------------------------
    # Metrics Update
    # -----------------------------
    def update_metrics(self, metrics: Dict[str, Dict]) -> None:
        self.metrics = metrics

    # -----------------------------
    # Status Update
    # -----------------------------
    @property
    def status(self) -> str:
        # Missing activity never erases independently observed critical risk.
        states = {self.direct_status, self.inherited_status}
        if "locked" in states or "critical" in states:
            return "locked" if self.direct_status == "locked" else "critical"
        if self.heartbeat["state"] == "timed_out" or "grey" in states:
            return "grey"
        return "warning" if "warning" in states else "green"

    @status.setter
    def status(self, value: str) -> None:
        if value not in self.VALID_STATUSES:
            raise ValueError(f"Invalid status: {value}")
        self.direct_status = "green" if value == "normal" else value

    def update_status(self, new_status: str) -> None:

        if new_status not in self.VALID_STATUSES:
            raise ValueError(f"Invalid status: {new_status}")

    # Hysteresis: avoid immediate flip from critical → green
        new_status = "green" if new_status == "normal" else new_status
        if self.direct_status == "critical" and new_status == "green":
           if len(self.status_history) < 1 or self.status_history[-1] != "green":
               self.status_history.append("green")
               return  # wait for confirmation

        self.direct_status = new_status
        self.status_history.append(new_status)
        self.status_history[:] = self.status_history[-5:]
    # -----------------------------
    # Failure Handling
    # -----------------------------
    def mark_failure(self, failure: Dict) -> None:
        """
        Inject system failure (schema mismatch, crash, etc.)
        """
        self.update_status("critical")
        self.metrics = {
            "system_failure": failure
        }

    # -----------------------------
    # Lock Node (due to upstream failure)
    # -----------------------------
    def lock(self) -> None:
        self.update_status("locked")

    # -----------------------------
    # Reset Node (for recovery scenarios)
    # -----------------------------
    def reset(self) -> None:
        self.direct_status = "green"
        self.inherited_status = "green"
        self.status_history.clear()
        self.assessment_complete = None
        self.heartbeat = {"state": "never_observed", "last_seen": None}
        self.metrics = {}

    # -----------------------------
    # Helper: Check if node is healthy
    # -----------------------------
    def is_healthy(self) -> bool:
        return self.status == "green" and self.assessment_complete is True

    # -----------------------------
    # Representation
    # -----------------------------
    def to_dict(self) -> Dict:
        return {
            "name": self.name,
            "owner": self.owner,
            "status": self.status,
            "direct_status": self.direct_status,
            "inherited_status": self.inherited_status,
            "direct_history": list(self.status_history),
            "assessment_complete": self.assessment_complete,
            "heartbeat": dict(self.heartbeat),
            "metrics": self.metrics,
            "upstream": [n.name for n in self.upstream],
            "downstream": [n.name for n in self.downstream],
        }
