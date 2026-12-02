from typing import Dict
import math

from guardrail_ai.wdag.node import Node


class WDAG:
    """
    Weighted Directed Acyclic Graph (WDAG)
    Manages nodes, dependencies, and failure propagation.
    """

    def __init__(self) -> None:
        self.nodes: Dict[str, Node] = {}
        self.weights = {}

    # -----------------------------
    # Node Management
    # -----------------------------
    def add_node(self, node: Node) -> None:
        if node.name in self.nodes:
            raise ValueError(f"Node '{node.name}' already exists.")

        self.nodes[node.name] = node

    def get_node(self, name: str) -> Node:
        if name not in self.nodes:
            raise ValueError(f"Node '{name}' not found.")

        return self.nodes[name]

    # -----------------------------
    # Edge Management
    # -----------------------------
    def add_edge(self, source: str, target: str, weight: float = 1.0) -> None:
        if source not in self.nodes or target not in self.nodes:
           raise ValueError("Both nodes must exist before creating an edge.")

        if not isinstance(weight, (int, float)) or not math.isfinite(weight) or weight < 0:
            raise ValueError("Edge weight must be finite and nonnegative")
        pending, visited = [self.nodes[target]], set()
        while pending:
            current = pending.pop()
            if current.name == source:
                raise ValueError("Edge would introduce a cycle")
            if current.name not in visited:
                visited.add(current.name)
                pending.extend(current.downstream)

        self.nodes[source].add_downstream(self.nodes[target])

    # store weight
        self.weights[(source, target)] = weight
    # -----------------------------
    # Failure Injection
    # -----------------------------
    def inject_failure(self, node_name: str, failure: Dict) -> None:
        """
        Inject a system failure into a node.
        This triggers downstream locking.
        """
        node = self.get_node(node_name)

        node.mark_failure(failure)

        # propagate impact
        self.propagate_impact(node)
        
        
    def _status_to_score(self, status: str) -> float:
        mapping = {
        "green": 1.0,
        "normal": 1.0,
        "warning": 0.6,
        "critical": 0.0,
        "locked": 0.0,
        "grey": 0.5,
    }
        return mapping.get(status, 0.0)
    # -----------------------------
    # Failure Propagation
    # -----------------------------
    def propagate_impact(self, node: Node) -> None:
        """Recompute inherited risk in DAG order, preserving direct evidence.

        Retain the existing edge gate (weight >= .5), not a new risk formula.
        Recalculation clears stale inheritance and combines all contributors.
        """
        degrees = {name: len(item.upstream) for name, item in self.nodes.items()}
        pending = [item for name, item in self.nodes.items() if degrees[name] == 0]
        visited = 0
        order = {"green": 0, "normal": 0, "warning": 1, "grey": 2, "critical": 3, "locked": 3}
        while pending:
            current = pending.pop(0)
            contributors = [parent.status for parent in current.upstream
                            if self.weights.get((parent.name, current.name), 1.0) >= 0.5]
            inherited = max(contributors, key=lambda status: order[status], default="green")
            current.inherited_status = "critical" if inherited == "locked" else inherited
            visited += 1
            for child in current.downstream:
                degrees[child.name] -= 1
                if degrees[child.name] == 0:
                    pending.append(child)
        if visited != len(self.nodes):
            raise ValueError("Graph contains a cycle")
    
    
    def reset(self) -> None:
        for node in self.nodes.values():
            node.reset()

    # -----------------------------
    # Graph State (for UI / API)
    # -----------------------------
    def to_dict(self) -> Dict:
        return {
            name: dict(node.to_dict(), downstream_weights={
                child.name: self.weights.get((name, child.name), 1.0) for child in node.downstream
            })
            for name, node in self.nodes.items()
        }
