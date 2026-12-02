"""
worker_auditor.py

Continuous Python Worker (Auditor) for Guardrail AI.
- Pulls batches from Redis vitals_queue
- Transforms ingestion payloads to DataFrame
- Runs VitalsEngine + WDAG executor
- Persists results to TimescaleDB
- Implements resilience with error handling and dead-letter queues

Usage:
    python worker_auditor.py
    
Environment Variables:
    REDIS_URL: Redis connection string (default: redis://localhost:6379)
    DB_USER: PostgreSQL user (required)
    DB_PASSWORD: PostgreSQL password
    DB_HOST: PostgreSQL host (required)
    DB_PORT: PostgreSQL port (required)
    DB_NAME: PostgreSQL database (required)
    WORKER_TIMEOUT: Read timeout in seconds (default: 30)
    BATCH_SIZE_LIMIT: Max items to process per batch (default: 1000)
"""

import json
import os
import logging
import sys
import pandas as pd
from guardrail_ai.core.database import connect_database
import psycopg
from psycopg.rows import dict_row
from datetime import datetime, timezone
from typing import Dict, List, Any, Optional, Callable
import redis
from redis import Redis
import time
import numpy as np
import hashlib
from copy import deepcopy


if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(errors="replace")

# Core Engine Imports
from guardrail_ai.core.vitals_engine import VitalsEngine
from guardrail_ai.config import DOMAIN_CONFIG
# Re-export the existing helpers for callers; baseline and worker share one runtime.
from guardrail_ai.metrics.transparency import (
    _artifact_cache_key, _load_artifact, _prepare_feature_frame,
    _load_background_frame, _build_prediction_function, _get_model_bundle,
    compute_shap_for_batch, model_bundle_cache,
)
from guardrail_ai.core.validator import Validator
from guardrail_ai.core.exceptions import GuardrailException
from guardrail_ai.wdag.node import Node
from guardrail_ai.wdag.graph import WDAG
from guardrail_ai.wdag.executor import WDAGExecutor
from guardrail_ai.wdag.heartbeat import HeartbeatMonitor
from guardrail_ai.digital_judge import DigitalJudge, GovernanceReportBuilder

# ============================================
# LOGGING SETUP
# ============================================
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s [%(levelname)s] %(name)s: %(message)s',
    handlers=[
        logging.FileHandler('worker_auditor.log'),
        logging.StreamHandler(sys.stdout)
    ]
)
logger = logging.getLogger(__name__)

# ============================================
# CONFIGURATION
# ============================================
REDIS_URL = os.getenv('REDIS_URL', 'redis://localhost:6379')
DB_USER = os.getenv('DB_USER')
DB_PASSWORD = os.getenv('DB_PASSWORD')
DB_HOST = os.getenv('DB_HOST')
DB_PORT = os.getenv('DB_PORT')
DB_NAME = os.getenv('DB_NAME')
WORKER_TIMEOUT = int(os.getenv('WORKER_TIMEOUT', '30'))
BATCH_SIZE_LIMIT = int(os.getenv('BATCH_SIZE_LIMIT', '1000'))
STORE_RAW_EVENTS = os.getenv('STORE_RAW_EVENTS', 'false').strip().lower() in {'1', 'true', 'yes', 'on'}

VITALS_QUEUE = 'vitals_queue'
PROCESSING_QUEUE = 'vitals_processing'
DEAD_LETTER_QUEUE = 'vitals_dead_letter'
# Session lock held on the processing DB connection; released on disconnect.
WORKER_LOCK_ID = 7344892104

# ============================================
# GLOBAL STATE
# ============================================
# Cache real model artifacts and SHAP explainers by model_id + version.
shap_validation_cache: Dict[str, bool] = {}
wdag_runtime_cache: Dict[str, Dict[str, Any]] = {}

def to_snake_case(name: str) -> str:
    result = []
    for index, char in enumerate(name):
        if char.isupper() and index > 0:
            result.append("_")
        result.append(char.lower())
    return "".join(result)


def to_camel_case(name: str) -> str:
    parts = name.split("_")
    return parts[0] + "".join(word.capitalize() for word in parts[1:])


def resolve_feature_value(features: Dict[str, Any], feature_name: str) -> Any:
    candidates = [
        feature_name,
        to_snake_case(feature_name),
        to_camel_case(feature_name),
        feature_name.lower(),
    ]
    for candidate in candidates:
        if candidate in features:
            return features[candidate]
    return None


def resolve_batch_feature_value(item: Dict[str, Any], features: Dict[str, Any], feature_name: str) -> Any:
    resolved = resolve_feature_value(features, feature_name)
    if resolved is not None:
        return resolved

    output = item.get("output")
    if isinstance(output, dict):
        resolved = resolve_feature_value(output, feature_name)
        if resolved is not None:
            return resolved

        if feature_name.lower() in {"score", "confidence", "probability"}:
            for key in ["score", "confidence", "probability"]:
                if isinstance(output.get(key), (int, float)):
                    return output[key]

    prediction = item.get("prediction")
    if isinstance(prediction, dict):
        resolved = resolve_feature_value(prediction, feature_name)
        if resolved is not None:
            return resolved

        if feature_name.lower() in {"score", "confidence", "probability"}:
            for key in ["value", "score", "confidence", "probability"]:
                if isinstance(prediction.get(key), (int, float)):
                    return prediction[key]

    return None


def extract_prediction_value(item: Dict[str, Any]) -> Any:
    prediction = item.get("prediction")
    if isinstance(prediction, dict):
        if "value" in prediction:
            return prediction["value"]
        for key in ["score", "probability", "confidence", "prediction"]:
            if key in prediction and isinstance(prediction[key], (int, float)):
                return prediction[key]

    if "output" in item:
        output = item["output"]
        if isinstance(output, (int, float, bool)):
            return int(output) if isinstance(output, bool) else output
        if isinstance(output, dict):
            for key in ["value", "prediction", "score", "probability", "confidence"]:
                if key in output and isinstance(output[key], (int, float)):
                    return output[key]
            status = output.get("status") or output.get("label")
            if isinstance(status, str):
                normalized = status.strip().lower()
                if normalized in {"approved", "accept", "accepted", "yes", "true", "positive", "allow"}:
                    return 1
                if normalized in {"rejected", "reject", "denied", "no", "false", "negative", "block"}:
                    return 0
    return None

# ============================================
# DATABASE CONNECTION
# ============================================
def get_db_connection():
    """Create a new PostgreSQL connection."""
    try:
        conn = connect_database(dict(DB_USER=DB_USER, DB_PASSWORD=DB_PASSWORD, DB_HOST=DB_HOST,
                                    DB_PORT=DB_PORT, DB_NAME=DB_NAME))
        return conn
    except Exception as e:
        logger.error("[ERROR] Database connection failed; check configuration and availability.")
        raise

# ============================================
# PAYLOAD TRANSFORMATION
# ============================================
def transform_payload_to_dataframe(
    payload: List[Dict[str, Any]],
    metadata: Dict[str, Any]
) -> pd.DataFrame:
    """
    Convert SDK ingestion payload into DataFrame for VitalsEngine.
    
    Expected payload item schema:
        {
            "eventId": "...",
            "modelId": "...",
            "timestamp": "...",
            "latencyMs": 123.45,
            "inputFeatures": {...},
            "prediction": {"value": 1, "label": "...", "confidence": 0.98, "type": "binary"},
            "metadata": {...}
        }
    
    Returns DataFrame with columns: feature_columns + prediction_column
    """
    rows = []
    
    prediction_column = metadata.get("prediction_column", "prediction")

    for item in payload:
        try:
            row = {}

            # Extract input features (normalized schema first, then legacy schema)
            features = {}
            if isinstance(item.get("inputFeatures"), dict):
                features = item["inputFeatures"]
            elif isinstance(item.get("input"), dict):
                features = item["input"]

            row.update(features)

            # Normalize required feature keys to metadata names.
            for feature_name in metadata.get("feature_columns", []):
                if feature_name not in row:
                    resolved = resolve_batch_feature_value(item, features, feature_name)
                    if resolved is not None:
                        row[feature_name] = resolved

            # Extract prediction value from normalized or legacy payload.
            prediction_value = extract_prediction_value(item)
            if prediction_value is not None:
                row[prediction_column] = prediction_value
            
            rows.append(row)
        except Exception as e:
            logger.warning(f"[WARN] Failed to transform event: {e}. Skipping item.")
            continue
    
    if not rows:
        raise ValueError("No valid rows transformed from payload")
    
    df = pd.DataFrame(rows)
    
    # Ensure all required columns exist
    required_cols = metadata.get("feature_columns", []) + [metadata.get("prediction_column", "prediction")]
    missing_cols = [col for col in required_cols if col not in df.columns]
    if missing_cols:
        raise ValueError(f"Missing required columns in transformed data: {missing_cols}")
    
    return df

# ============================================
# ENGINE & GRAPH FACTORY
# ============================================
def build_engine_and_graph(
    model_id: str,
    baseline: Dict[str, Any],
    metadata: Dict[str, Any],
    *, signature=None,
) -> tuple:
    """
    Build VitalsEngine and reuse WDAG graph/heartbeat state per model.

    VitalsEngine is created per batch because metadata can contain
    batch-scoped SHAP values.

    WDAG graph and heartbeat are cached per model_id so node status,
    hysteresis, and heartbeat state can persist across batches.
    """
    engine = VitalsEngine(baseline=baseline, metadata=metadata)

    signature = signature or runtime_signature(baseline, metadata)
    runtime = wdag_runtime_cache.get(model_id)
    if runtime is not None and runtime.get("signature") != signature:
        runtime = None

    if runtime is None:
        graph = WDAG()

        data_node = Node("Data_Stream", "Data Engineer")
        intercept_node = Node("Model", "Middleware")
        vitals_node = Node("Vitals_Engine", "Analysis")

        graph.add_node(data_node)
        graph.add_node(intercept_node)
        graph.add_node(vitals_node)

        graph.add_edge("Data_Stream", "Model", weight=1.0)
        graph.add_edge("Model", "Vitals_Engine", weight=1.0)

        heartbeat = HeartbeatMonitor(graph)

        runtime = {
            "graph": graph,
            "heartbeat": heartbeat,
            "persistence": engine.persistence,
            "signature": signature,
            "restored": False,
            "last_metrics": {},
            "last_measurement_time": None,
            "domain": metadata.get("domain", "standard"),
        }
        wdag_runtime_cache[model_id] = runtime

        logger.info(f"[OK] Created persistent WDAG runtime for {model_id}")
    else:
        graph = runtime["graph"]
        heartbeat = runtime["heartbeat"]
        logger.debug(f"[OK] Reusing persistent WDAG runtime for {model_id}")

    executor = WDAGExecutor(graph, engine)
    executor.heartbeat = heartbeat
    engine.persistence = runtime["persistence"]

    return engine, graph, executor


def runtime_signature(baseline, metadata):
    """Model/config-specific identity; SHAP arrays and node envelope are batch data."""
    config = {key: value for key, value in metadata.items() if key not in {"shap_values", "node_name", "model_name"}}
    encoded = json.dumps([1, baseline, config, DOMAIN_CONFIG.get(metadata.get("domain"))], sort_keys=True, allow_nan=False)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def copy_runtime(runtime):
    if runtime is None:
        return None
    copied = deepcopy(runtime)
    copied["heartbeat"].clock = runtime["heartbeat"].clock
    return copied


def runtime_checkpoint(runtime):
    return {
        "version": 1, "signature": runtime["signature"],
        "metric_history": {name: list(history) for name, history in runtime["persistence"].metric_history.items()},
        "nodes": {name: {"direct_status": node.direct_status,
                         "direct_history": list(node.status_history),
                         "assessment_complete": node.assessment_complete}
                  for name, node in runtime["graph"].nodes.items()},
        "last_seen": {name: timestamp.isoformat() for name, timestamp in runtime["heartbeat"].last_seen.items()},
        "timed_out": sorted(runtime["heartbeat"].timed_out),
        "last_measurement_time": runtime["last_measurement_time"],
    }


def restore_runtime_state(db_conn, model_id, runtime):
    """Restore only committed, compatible JSON checkpoints; never guess from legacy statuses."""
    with db_conn.cursor(row_factory=dict_row) as cursor:
        cursor.execute("""
            SELECT time, metrics, wdag_trace FROM (
                SELECT time, metrics, wdag_trace FROM model_vitals WHERE model_id = %s
                UNION ALL
                SELECT time, metrics_json AS metrics, wdag_status_json AS wdag_trace
                FROM governance_decisions WHERE model_id = %s AND metrics_json ? '_runtime_state'
            ) states ORDER BY time DESC LIMIT 1;
        """, (model_id, model_id))
        row = cursor.fetchone()
    runtime["restored"] = True
    if not row or not row.get("metrics"):
        return False
    metrics = _normalize_json_field(row["metrics"], "metrics")
    checkpoint = metrics.get("_runtime_state", {})
    if checkpoint.get("version") != 1 or checkpoint.get("signature") != runtime["signature"]:
        return False
    for name, history in checkpoint["metric_history"].items():
        if any(status not in {"normal", "warning", "critical"} for status in history):
            raise ValueError("Invalid persisted metric history")
        runtime["persistence"].metric_history[name] = list(history[-5:])
    graph = runtime["graph"]
    trace = _normalize_json_field(row.get("wdag_trace", {}), "wdag_trace")
    for name, state in checkpoint["nodes"].items():
        if name in graph.nodes:
            node = graph.nodes[name]
            node.status = state["direct_status"]
            node.status_history = list(state["direct_history"][-5:])
            node.assessment_complete = state["assessment_complete"]
            node.metrics = trace.get(name, {}).get("metrics", {})
    heartbeat = runtime["heartbeat"]
    heartbeat.timed_out = set(checkpoint["timed_out"])
    for name, timestamp in checkpoint["last_seen"].items():
        if name in graph.nodes:
            heartbeat.last_seen[name] = datetime.fromisoformat(timestamp)
            graph.nodes[name].heartbeat = {"state": "timed_out" if name in heartbeat.timed_out else "recent", "last_seen": timestamp}
    graph.propagate_impact(next(iter(graph.nodes.values())))
    runtime["last_metrics"] = metrics
    runtime["last_measurement_time"] = checkpoint["last_measurement_time"]
    return True


def restore_observed_runtimes(db_conn):
    """Idle monitoring after restart covers only models with real committed observations."""
    with db_conn.cursor(row_factory=dict_row) as cursor:
        cursor.execute("""
            SELECT b.model_id FROM model_baselines b
            JOIN LATERAL (
                SELECT metrics FROM model_vitals WHERE model_id = b.model_id
                ORDER BY time DESC LIMIT 1
            ) latest ON TRUE WHERE latest.metrics ? '_runtime_state';
        """)
        model_ids = [row["model_id"] for row in cursor.fetchall()]
    for model_id in model_ids:
        baseline, metadata = load_model_config(db_conn, model_id)
        build_engine_and_graph(model_id, baseline, metadata)
        restore_runtime_state(db_conn, model_id, wdag_runtime_cache[model_id])


def validate_shap_runtime_config(model_id: str, metadata: Dict[str, Any]) -> None:
    """
    One-time runtime smoke check for SHAP config and artifacts per model version.
    Fails fast with clear messages to prevent silent explainability drift.
    """
    cache_key = _artifact_cache_key(model_id, metadata)
    if shap_validation_cache.get(cache_key):
        return

    model_path = metadata.get("model_artifact_path")
    if not model_path:
        logger.info(f"[INFO] SHAP runtime validation skipped for {cache_key}: no model_artifact_path configured")
        shap_validation_cache[cache_key] = True
        return

    Validator.validate_shap_metadata(metadata)

    if not os.path.exists(model_path):
        raise ValueError(f"model_artifact_path not found: {model_path}")

    preprocessor_path = metadata.get("preprocessor_artifact_path")
    if preprocessor_path and not os.path.exists(preprocessor_path):
        raise ValueError(f"preprocessor_artifact_path not found: {preprocessor_path}")

    background_path = metadata.get("shap_background_path")
    if background_path and not os.path.exists(background_path):
        raise ValueError(f"shap_background_path not found: {background_path}")

    shap_validation_cache[cache_key] = True
    logger.info(f"[OK] SHAP runtime config validated for {cache_key}")


# ============================================
# MODEL CONFIG LOADING (DB-backed)
# ============================================
def _normalize_json_field(value: Any, field_name: str) -> Dict[str, Any]:
    if isinstance(value, dict):
        return value
    if isinstance(value, str):
        parsed = json.loads(value)
        if isinstance(parsed, dict):
            return parsed
    raise ValueError(f"{field_name} must be a JSON object")


def load_model_config(db_conn: psycopg.Connection, model_id: str) -> tuple[Dict[str, Any], Dict[str, Any]]:
    """
    Load baseline and metadata for a model from the model_baselines table.
    This is the production source of truth for worker configuration.
    """
    with db_conn.cursor(row_factory=dict_row) as cursor:
        cursor.execute(
            """
            SELECT
                b.baseline,
                b.metadata,
                b.version,
                m.model_name,
                m.domain AS model_domain
            FROM model_baselines b
            LEFT JOIN models m ON m.model_id = b.model_id
            WHERE b.model_id = %s
            LIMIT 1;
            """,
            (model_id,),
        )
        row = cursor.fetchone()

    if not row:
        raise ValueError(
            f"No baseline metadata found for model '{model_id}'. "
            "Register the model in model_baselines before starting the worker."
        )

    baseline = _normalize_json_field(row["baseline"], "baseline")
    metadata = _normalize_json_field(row["metadata"], "metadata")

    version = row.get("version")
    if version:
        metadata["model_version"] = str(version)

    if row.get("model_name") and not metadata.get("model_name"):
        metadata["model_name"] = row["model_name"]

    if row.get("model_domain") and not metadata.get("domain"):
        metadata["domain"] = row["model_domain"]

    return baseline, metadata


def enrich_metadata_from_batch(metadata: Dict[str, Any], batch: Dict[str, Any]) -> Dict[str, Any]:
    """Merge runtime envelope metadata without overriding DB-required config."""
    result = dict(metadata)
    batch_meta = batch.get("metadata") if isinstance(batch.get("metadata"), dict) else {}
    payload = batch.get("payload") if isinstance(batch.get("payload"), list) else []
    event_meta = payload[0].get("metadata") if payload and isinstance(payload[0], dict) and isinstance(payload[0].get("metadata"), dict) else {}

    merged = {
        **batch_meta,
        **event_meta,
    }

    if isinstance(merged.get("domain"), str) and merged["domain"].strip():
        result.setdefault("domain", merged["domain"].strip())

    if isinstance(merged.get("prediction_type"), str) and merged["prediction_type"].strip():
        result.setdefault("prediction_type", merged["prediction_type"].strip())

    if isinstance(merged.get("model_version"), str) and merged["model_version"].strip():
        result.setdefault("model_version", merged["model_version"].strip())

    if isinstance(merged.get("node_name"), str) and merged["node_name"].strip():
        result["node_name"] = merged["node_name"].strip()

    return result


def upsert_model_registry(cursor: psycopg.Cursor, model_id: str, metadata: Dict[str, Any]) -> None:
    model_name = str(metadata.get("model_name") or model_id)
    domain = str(metadata.get("domain") or "standard")
    cursor.execute(
        """
        INSERT INTO models (model_id, model_name, domain)
        VALUES (%s, %s, %s)
        ON CONFLICT (model_id)
        DO UPDATE SET
            model_name = EXCLUDED.model_name,
            domain = EXCLUDED.domain,
            updated_at = NOW();
        """,
        (model_id, model_name, domain),
    )


def persist_shap_summary(
    cursor: psycopg.Cursor,
    event_time: datetime,
    model_id: str,
    batch_id: str,
    metrics: Dict[str, Any],
) -> None:
    top_features = metrics.get("shap_top_features")
    if not isinstance(top_features, list) or not top_features:
        return

    records = []
    for item in top_features[:5]:
        name = item.get("name") if isinstance(item, dict) else None
        weight = item.get("weight") if isinstance(item, dict) else None
        if isinstance(name, str) and name and isinstance(weight, (int, float)):
            records.append((event_time, model_id, batch_id, name, float(weight)))

    if records:
        cursor.executemany(
            """
            INSERT INTO shap_summary (time, model_id, batch_id, feature_name, shap_value)
            VALUES (%s, %s, %s, %s, %s);
            """,
            records,
        )


def persist_node_status_history(
    cursor: psycopg.Cursor,
    event_time: datetime,
    model_id: str,
    batch_id: str,
    wdag_trace: Dict[str, Any],
) -> None:
    records = []
    for node in wdag_trace.values():
        if not isinstance(node, dict):
            continue
        node_name = node.get("name")
        status = node.get("status")
        if isinstance(node_name, str) and isinstance(status, str):
            records.append((event_time, model_id, batch_id, node_name, status))

    if records:
        cursor.executemany(
            """
            INSERT INTO node_status_history (time, model_id, batch_id, node_name, status)
            VALUES (%s, %s, %s, %s, %s);
            """,
            records,
        )


def persist_heartbeat_log(
    cursor: psycopg.Cursor,
    event_time: datetime,
    model_id: str,
    wdag_trace: Dict[str, Any],
) -> None:
    records = []
    for node in wdag_trace.values():
        if not isinstance(node, dict):
            continue
        node_name = node.get("name")
        status = node.get("status")
        heartbeat = node.get("heartbeat", {})
        if isinstance(node_name, str) and heartbeat.get("state") in {"recent", "timed_out"}:
            alive = heartbeat["state"] == "recent"
            records.append((event_time, model_id, node_name, alive))

    if records:
        cursor.executemany(
            """
            INSERT INTO heartbeat_log (time, model_id, node_name, alive)
            VALUES (%s, %s, %s, %s);
            """,
            records,
        )


def load_node_state(
    db_conn: psycopg.Connection,
    model_id: str,
) -> Dict[str, Any]:
    """
    Legacy status-history inspection helper. Production restoration now uses
    compatible runtime checkpoints, not status-write timestamps as heartbeats.
    The returned last_seen is a status event time, not independent SDK activity.

    Returns a dict mapping node_name -> {"status": str, "last_seen": datetime}.
    Returns empty dict if no prior history exists (first-ever batch for this model).
    """
    try:
        with db_conn.cursor(row_factory=dict_row) as cursor:
            cursor.execute(
                """
                SELECT DISTINCT ON (node_name)
                    node_name,
                    status,
                    time AS last_seen
                FROM node_status_history
                WHERE model_id = %s
                ORDER BY node_name, time DESC;
                """,
                (model_id,),
            )
            rows = cursor.fetchall()

        if not rows:
            logger.debug(f"[INFO] No prior node state for model {model_id} (first batch)")
            return {}

        state = {}
        for row in rows:
            state[row["node_name"]] = {
                "status": row["status"],
                "last_seen": row["last_seen"],
            }

        logger.info(f"[OK] Loaded prior node state for model {model_id}: {list(state.keys())}")
        return state

    except Exception as e:
        logger.warning(f"[WARN] Failed to load node state for model {model_id}: {e}")
        return {}


def persist_governance_decision(
    cursor: psycopg.Cursor,
    event_time: datetime,
    model_id: str,
    batch_id: str,
    domain: str,
    environment: str,
    decision_dict: Dict[str, Any],
    report_dict: Dict[str, Any],
    wdag_trace_dict: Dict[str, Any],
    metrics: Dict[str, Any],
) -> None:
    cursor.execute(
        """
        INSERT INTO governance_decisions
            (time, model_id, domain, environment, batch_id,
             diagnosis, severity, confidence, recommended_action, verdict,
             governance_health, decision_json, report_json, wdag_status_json, metrics_json)
        VALUES (%s, %s, %s, %s, %s,
                %s, %s, %s, %s, %s,
                %s, %s, %s, %s, %s);
        """,
        (
            event_time,
            model_id,
            domain,
            environment,
            batch_id,
            decision_dict.get("diagnosis"),
            decision_dict.get("severity"),
            decision_dict.get("confidence"),
            decision_dict.get("recommended_action"),
            decision_dict.get("verdict"),
            report_dict.get("governance_health"),
            json.dumps(decision_dict),
            json.dumps(report_dict),
            json.dumps(wdag_trace_dict),
            json.dumps(metrics),
        ),
    )


def check_idle_heartbeats(db_conn):
    """Evaluate silence on the existing worker polling loop, without fake vitals.

    A transition is committed once using existing governance/history tables.
    Historical metrics remain labelled historical; they are not recomputed.
    """
    transitions = []
    for model_id, runtime in list(wdag_runtime_cache.items()):
        previous = copy_runtime(runtime)
        timed_out = runtime["heartbeat"].check_timeouts()
        if not timed_out:
            continue
        try:
            event_time = runtime["heartbeat"].clock()
            batch_id = f"heartbeat:{model_id}:{max(runtime['heartbeat'].last_seen.values()).isoformat()}"
            metrics = deepcopy(runtime["last_metrics"])
            metrics.pop("_runtime_state", None)
            metrics["evidence_freshness"] = "historical"
            metrics["_runtime_state"] = runtime_checkpoint(runtime)
            trace = runtime["graph"].to_dict()
            context = {
                "model_id": model_id, "domain": runtime["domain"],
                "environment": os.getenv("GUARDRAIL_ENV", "Production"),
                "metrics": metrics, "threshold_results": metrics,
                "evidence_is_current": False,
                "wdag_status": {"nodes": trace, "heartbeat_status": "timeout",
                                "timed_out_nodes": timed_out},
            }
            decision = DigitalJudge().judge(context)
            report = GovernanceReportBuilder().build(decision, context)
            with db_conn.cursor() as cursor:
                persist_node_status_history(cursor, event_time, model_id, batch_id, trace)
                persist_heartbeat_log(cursor, event_time, model_id, trace)
                persist_governance_decision(cursor, event_time, model_id, batch_id,
                    runtime["domain"], context["environment"], decision, report, trace, metrics)
            db_conn.commit()
            runtime["last_metrics"] = metrics
            transitions.append(model_id)
        except Exception:
            db_conn.rollback()
            wdag_runtime_cache[model_id] = previous
            raise
    return transitions

# ============================================
# BATCH PROCESSING
# ============================================
def _vital_values(metrics: Dict[str, Any]) -> tuple:
    """Derive cards from evidence; only fairness/privacy may be unavailable.

    Fairness is 1 - unsigned SPD for bounded favourable-outcome predictions.
    Security is the mean per-feature in-distribution fraction (1 - OOD), not
    a claim of adversarial robustness. Raw metrics remain unchanged.
    """
    values = {}
    for name in ("statistical_parity", "psi", "linf", "ood_score", "privacy_score", "shap_importance"):
        entry = metrics.get(name)
        if (name in {"statistical_parity", "privacy_score"} and isinstance(entry, dict)
                and entry.get("availability") in {"NOT_APPLICABLE", "INSUFFICIENT_EVIDENCE"}
                and entry.get("status") in {"not_applicable", "insufficient_evidence", "no_baseline"}
                and entry.get("reason")):
            raw_value = entry.get("value")
            if raw_value is not None and (
                entry["availability"] == "NOT_APPLICABLE" or not np.isfinite(raw_value) or not 0 <= raw_value <= 1
            ):
                raise ValueError(f"Unavailable measurement contains invalid evidence: {name}")
            values[name] = None
            continue
        if (not isinstance(entry, dict) or entry.get("status") not in {"normal", "warning", "critical"}
                or entry.get("availability") not in {None, "AVAILABLE"}):
            raise ValueError(f"Required measurement or compatible baseline unavailable: {name}")
        value = entry.get("value")
        if not isinstance(value, (int, float, np.number)) or not np.isfinite(value):
            raise ValueError(f"Required measurement is not finite: {name}")
        value = float(value)
        if value < 0 or (name not in {"psi", "linf"} and value > 1):
            raise ValueError(f"Required measurement is out of range: {name}")
        values[name] = value
    return (
        1 - values["statistical_parity"] if values["statistical_parity"] is not None else None,
        # Bounded display index, not a probability: saturates at zero for PSI >= 1.
        # Raw PSI remains unchanged for thresholds, governance and trend charts.
        max(0.0, 1 - values["psi"]),
        1 - values["ood_score"],
        values["privacy_score"],
        values["shap_importance"],
    )


def process_batch(
    batch: Dict[str, Any],
    redis_client: Redis,
    db_conn: psycopg.Connection,
    *, raise_errors: bool = False,
) -> bool:
    """
    Process one batch from Redis.
    Returns True if successful, False otherwise.
    """
    model_id = None
    previous_runtime = None
    committed = False
    try:
        if not isinstance(batch, dict):
            raise ValueError('Batch must be an object')
        model_id, batch_id = batch.get('modelId'), batch.get('batchId')
        if not all(isinstance(value, str) and value.strip() for value in (model_id, batch_id)):
            model_id = None
            raise ValueError('Nonempty modelId and batchId strings required')
        previous_runtime = copy_runtime(wdag_runtime_cache.get(model_id))
        payload = batch.get('payload')
        if not isinstance(payload, list) or not payload or not all(isinstance(event, dict) for event in payload):
            raise ValueError('Nonempty event-object payload required')
        identity = {name: batch.get(name, {}) for name in ('modelId','batchId','payload','metadata')}
        digest = hashlib.sha256(json.dumps(identity, sort_keys=True, separators=(',', ':'),
                                           allow_nan=False).encode('utf-8')).hexdigest()
        with db_conn.cursor() as cursor:
            cursor.execute('SELECT payload_hash FROM processed_batches WHERE model_id=%s AND batch_id=%s',
                           (model_id,batch_id))
            existing = cursor.fetchone()
            if existing:
                if existing[0] != digest:
                    raise ValueError('Conflicting logical batch identity')
                # Restore committed state, including a previously ambiguous commit;
                # do not recalculate metrics, advance history or refresh activity.
                baseline, metadata = load_model_config(db_conn, model_id)
                build_engine_and_graph(model_id, baseline, metadata)
                restore_runtime_state(db_conn, model_id, wdag_runtime_cache[model_id])
                db_conn.commit()
                committed = True
                return True
            cursor.execute("""SELECT 1 FROM model_vitals WHERE model_id=%s AND batch_id=%s
                UNION ALL SELECT 1 FROM governance_decisions WHERE model_id=%s AND batch_id=%s LIMIT 1""",
                (model_id,batch_id,model_id,batch_id))
            if cursor.fetchone():
                raise ValueError('Legacy committed identity requires operator reconciliation')

        logger.info(f"[INFO] Processing batch {batch_id} (Model: {model_id}, Items: {len(payload)})")
        
      
        baseline, metadata = load_model_config(db_conn, model_id)
        metadata = enrich_metadata_from_batch(metadata, batch)
        signature = runtime_signature(baseline, metadata)
        if previous_runtime and previous_runtime.get("signature") != signature:
            # A changed path/version/config must not reuse an old SHAP bundle.
            key = _artifact_cache_key(model_id, metadata)
            model_bundle_cache.pop(key, None)
            shap_validation_cache.pop(key, None)

       
        validate_shap_runtime_config(model_id, metadata)
        
        # 2. Transform payload to DataFrame
        df = transform_payload_to_dataframe(payload, metadata)
        logger.debug(f"[OK] Transformed {len(df)} rows into DataFrame")
        
        # 2.5. COMPUTE SHAP FROM REAL MODEL ARTIFACT
        shap_result = compute_shap_for_batch(df, metadata, model_id)
        if not shap_result.get("available"):
            raise ValueError(f"SHAP measurement unavailable: {shap_result.get('reason')}")
        metadata_with_shap = dict(metadata)
        metadata_with_shap["shap_values"] = shap_result.get("shap_values")
        
        # 3. Build or fetch engine and graph
        engine, graph, executor = build_engine_and_graph(model_id, baseline, metadata_with_shap, signature=signature)

        runtime = wdag_runtime_cache[model_id]
        runtime["domain"] = metadata.get("domain", "standard")
        if not runtime["restored"]:
            restore_runtime_state(db_conn, model_id, runtime)

        # 4. Execute WDAG
        results = executor.run("Data_Stream", df)
        logger.info(f"[INFO] WDAG execution complete. Status: {results.get('status', 'unknown')}")
        if results.get("error") or results.get("status") not in {"normal", "warning", "critical"}:
            raise ValueError("Batch metric evaluation failed in WDAG executor")
        
        # 5. Extract metrics and vitals
        metrics = results.get("metrics")
        if not isinstance(metrics, dict) or not metrics:
            raise ValueError("Batch evaluation produced no metric evidence")
        overall_status = results["status"]
        fairness, stability, security, privacy, transparency = _vital_values(metrics)
        metrics["measurement_semantics"] = "vitals_v2"
        metrics["evaluation_complete"] = fairness is not None and privacy is not None

        # Attach structured SHAP details for API/dashboard consumption.
        metrics["shap_feature_importance"] = shap_result.get("feature_importance", {})
        metrics["shap_top_features"] = shap_result.get("top_features", [])
        metrics["shap_status"] = {
            "available": shap_result.get("available", False),
            "reason": shap_result.get("reason", "unknown"),
            "model_version": shap_result.get("model_version", "unknown"),
            "explainer_type": shap_result.get("explainer_type", "unknown"),
        }
        event_time = executor.heartbeat.clock()
        runtime["last_measurement_time"] = event_time.isoformat()
        metrics["last_measurement_time"] = runtime["last_measurement_time"]
        metrics["evidence_freshness"] = "current"
        metrics["_runtime_state"] = runtime_checkpoint(runtime)
        
        # Extract WDAG trace
        wdag_trace_dict = graph.to_dict()
        wdag_trace_json = json.dumps(wdag_trace_dict)
        metrics_json = json.dumps(metrics)

        # Governance is required: any failure rolls back the complete batch.
        governance_input = {
            'model_id': model_id, 'domain': metadata.get('domain', 'standard'),
            'environment': os.getenv('GUARDRAIL_ENV', 'Production'),
            'threshold_results': metrics, 'metrics': metrics,
            'wdag_status': {'nodes': wdag_trace_dict},
        }
        decision_dict = DigitalJudge().judge(governance_input)
        report_dict = GovernanceReportBuilder().build(decision_dict, governance_input)

        # 6. Insert into TimescaleDB
        cursor = db_conn.cursor()
        cursor.execute('INSERT INTO processed_batches(model_id,batch_id,payload_hash) VALUES (%s,%s,%s)',
                       (model_id,batch_id,digest))
        upsert_model_registry(cursor, model_id, metadata)
        
        insert_query = """
            INSERT INTO model_vitals 
            (time, model_id, fairness, stability, security, privacy, transparency, status, wdag_trace, metrics, batch_id, sample_size) 
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        """
        
        record = (
            event_time,
            model_id,
            float(fairness) if fairness is not None else None,
            float(stability),
            float(security),
            float(privacy) if privacy is not None else None,
            float(transparency),
            overall_status,
            wdag_trace_json,
            metrics_json,
            batch_id,
            len(df)
        )
        
        cursor.execute(insert_query, record)

        persist_shap_summary(cursor, event_time, model_id, batch_id, metrics)
        persist_node_status_history(cursor, event_time, model_id, batch_id, wdag_trace_dict)
        persist_heartbeat_log(cursor, event_time, model_id, wdag_trace_dict)

        persist_governance_decision(
            cursor, event_time, model_id, batch_id, metadata.get('domain', 'standard'),
            os.getenv('GUARDRAIL_ENV', 'Production'), decision_dict, report_dict,
            wdag_trace_dict, metrics,
        )

        if STORE_RAW_EVENTS:
            cursor.execute(
                """
                INSERT INTO raw_inference_events (time, model_id, batch_id, payload)
                VALUES (%s, %s, %s, %s);
                """,
                (event_time, model_id, batch_id, json.dumps(payload)),
            )

        db_conn.commit()
        committed = True
        runtime["last_metrics"] = deepcopy(metrics)
        cursor.close()
        
        logger.info(f"[OK] Batch {batch_id} persisted to TimescaleDB. Status: {overall_status}")
        return True
        
    except Exception as error:
        # Keep secrets/payload values out of diagnostics; the queue retains evidence.
        logger.error('Batch did not complete (%s); committed evidence will be checked before retry.', type(error).__name__)
        try:
            db_conn.rollback()
        except psycopg.Error:
            pass
        if raise_errors:
            raise
        return False
    finally:
        if not committed and model_id is not None:
            if previous_runtime is None:
                wdag_runtime_cache.pop(model_id, None)
            else:
                wdag_runtime_cache[model_id] = previous_runtime

# ============================================
# MAIN WORKER LOOP
# ============================================
def main():
    """Single owner, recoverable FIFO claims, commit before acknowledgement."""
    redis_client = db_conn = None
    try:
        redis_client = redis.from_url(REDIS_URL)
        redis_client.ping()
        db_conn = get_db_connection()
        with db_conn.cursor() as cursor:
            cursor.execute("SELECT pg_try_advisory_lock(%s), to_regclass('public.processed_batches')", (WORKER_LOCK_ID,))
            owner, ledger = cursor.fetchone()
            if not owner or ledger is None:
                raise RuntimeError('One worker is permitted; batch-ledger migration must be installed')
        restore_observed_runtimes(db_conn)
        db_conn.commit()
        reload_runtime = False
        while True:
            try:
                # Prove this same owning DB session is alive before any claim.
                with db_conn.cursor() as cursor:
                    cursor.execute('SELECT 1')
                db_conn.commit()
                if reload_runtime:
                    restore_observed_runtimes(db_conn)
                    db_conn.commit()
                    reload_runtime = False
                check_idle_heartbeats(db_conn)
                raw = redis_client.lindex(PROCESSING_QUEUE, -1)
                if raw is None:
                    raw = redis_client.blmove(VITALS_QUEUE, PROCESSING_QUEUE, WORKER_TIMEOUT,
                                              src='RIGHT', dest='LEFT')
                if raw is None:
                    continue
                try:
                    batch = json.loads(raw)
                    process_batch(batch, redis_client, db_conn, raise_errors=True)
                except (ValueError, GuardrailException):
                    # Atomic terminal transfer: failed destination write leaves source.
                    moved = redis_client.eval("""
                        if redis.call('LINDEX', KEYS[1], -1) ~= ARGV[1] then return 0 end
                        redis.call('LPUSH', KEYS[2], ARGV[1])
                        redis.call('RPOP', KEYS[1])
                        return 1
                    """, 2, PROCESSING_QUEUE, DEAD_LETTER_QUEUE, raw)
                    if moved != 1:
                        raise RuntimeError('In-flight ownership mismatch')
                    logger.warning('Permanent batch failure transferred to dead-letter queue for review.')
                    continue
                if redis_client.lrem(PROCESSING_QUEUE, -1, raw) != 1:
                    raise RuntimeError('Acknowledgement mismatch; inspect in-flight state')
            except (redis.RedisError, psycopg.Error, RuntimeError, TypeError) as error:
                logger.error('Worker operation failed (%s); in-flight work retained; retrying in five seconds.', type(error).__name__)
                if getattr(db_conn, 'closed', False) or getattr(db_conn, 'broken', False):
                    # A lost DB session also loses ownership. Exit; never claim/recover
                    # again without reacquiring the single-worker lock on restart.
                    return 1
                try:
                    db_conn.rollback()
                except psycopg.Error:
                    return 1
                reload_runtime = True
                time.sleep(5)
    except KeyboardInterrupt:
        logger.info('Worker stopped; unacknowledged claims remain recoverable.')
    except Exception as error:
        logger.error('Worker cannot start (%s); verify ownership, database migration and service configuration.', type(error).__name__)
        return 1
    finally:
        if db_conn is not None:
            db_conn.close()
        if redis_client is not None:
            redis_client.close()
    return 0

if __name__ == "__main__":
    sys.exit(main())
