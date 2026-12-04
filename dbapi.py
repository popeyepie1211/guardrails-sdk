from fastapi import FastAPI, HTTPException, Query, UploadFile, File, Form, Depends, Request
from fastapi.middleware.cors import CORSMiddleware
import psycopg
from psycopg.rows import dict_row
import json
import io
import os
import sys
import logging
import shutil
import hmac
import numpy as np
from starlette.responses import JSONResponse
from guardrail_ai.core.database import connect_database
from guardrail_ai.core.validator import Validator
from guardrail_ai.core.vitals_engine import VitalsEngine
from guardrail_ai.metrics.stability import PSI
from guardrail_ai.metrics.transparency import compute_shap_for_batch, _get_model_bundle, SHAPExplainability
import pandas as pd
from dotenv import load_dotenv
from datetime import datetime, timedelta
from typing import List, Dict, Optional, Any

load_dotenv()

# ---------------------------------------------------------------------------
# Production baseline initializer — root-level module
# ---------------------------------------------------------------------------
_REPO_ROOT = os.path.dirname(os.path.abspath(__file__))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from baseline_initializer import (
    compute_baseline,
    build_metadata,
    save_baseline_to_db,
    registration_transaction,
    DuplicateRegistrationError,
)

# ---------------------------------------------------------------------------
# Task-1 artifact storage
# ---------------------------------------------------------------------------
from guardrail_ai.core.artifact_storage import (
    save_model_artifact,
    save_preprocessor_artifact,
    save_background_artifact,
    ArtifactStorageError,
    ArtifactPathError,
    _sanitize_component,
    ARTIFACT_STORAGE_ROOT,
    MAX_ARTIFACT_SIZE_MB,
)
from guardrail_ai.core.api_keys import generate_api_key, hash_api_key

logger = logging.getLogger("dbapi")

# Valid enum sets (kept in sync with baseline_initializer.py CLI choices)
_VALID_DOMAINS = {"healthcare", "finance", "standard"}
_VALID_PREDICTION_TYPES = {"probability", "binary", "multiclass", "regression"}

app = FastAPI(title="Guardrails Governance API")


def _require_registration_authorization(headers):
    expected = os.getenv('GUARDRAIL_REGISTRATION_TOKEN')
    if not expected or not expected.strip():
        raise HTTPException(503, 'Registration authorization is not configured.')
    if not hmac.compare_digest(headers.get(b'authorization', b''), b'Bearer ' + expected.encode('utf-8')):
        raise HTTPException(401, 'Trusted operator authorization required.')


def authorize_registration(request: Request):
    # Route-level guard also protects future mounts/path configuration changes.
    _require_registration_authorization(dict(request.scope.get('headers', [])))


class RegistrationBoundary:
    """Authorize before FastAPI parses multipart bodies; bound streamed uploads."""
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        path = scope.get('path', '').removeprefix(scope.get('root_path', ''))
        if scope['type'] != 'http' or path.rstrip('/') != '/api/models/register':
            return await self.app(scope, receive, send)
        headers = dict(scope.get('headers', []))
        try:
            _require_registration_authorization(headers)
        except HTTPException as error:
            return await JSONResponse({'detail': error.detail}, error.status_code)(scope, receive, send)
        try:
            limit = int(os.getenv('MAX_REGISTRATION_REQUEST_MB', '100')) * 1024 * 1024
            if limit <= 0:
                raise ValueError()
            length = int(headers.get(b'content-length', b'0'))
            if length < 0:
                raise ValueError()
        except ValueError:
            return await JSONResponse({'detail': 'Invalid registration request size configuration or header.'}, 400)(scope, receive, send)
        if length > limit:
            return await JSONResponse({'detail': 'Registration request exceeds upload limit.'}, 413)(scope, receive, send)
        consumed = 0

        async def bounded_receive():
            nonlocal consumed
            message = await receive()
            consumed += len(message.get('body', b''))
            if consumed > limit:
                raise HTTPException(413, 'Registration request exceeds upload limit.')
            return message

        async def private_response(message):
            if message['type'] == 'http.response.start':
                message['headers'] = list(message.get('headers', [])) + [(b'cache-control', b'no-store')]
            await send(message)

        await self.app(scope, bounded_receive, private_response)


app.add_middleware(RegistrationBoundary)


app.add_middleware(
    CORSMiddleware,
    allow_origins=["http://localhost:5173"], 
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

def get_db_connection():
    return connect_database()

@app.get("/health")
def health_check():
    """Health check endpoint."""
    try:
        conn = get_db_connection()
        cursor = conn.cursor()
        cursor.execute("SELECT 1")
        cursor.close()
        conn.close()
        return {"status": "healthy", "timestamp": datetime.now().isoformat()}
    except Exception as e:
        raise HTTPException(status_code=503, detail="Database unavailable; check server configuration.")

def _parse_vitals_record(result):
    """Keep nullable card values and their JSON availability evidence intact."""
    record = dict(result)
    for field in ("metrics", "wdag_trace"):
        if isinstance(record.get(field), str):
            try:
                record[field] = json.loads(record[field])
            except (ValueError, TypeError):
                pass
    return record


@app.get("/api/vitals/latest")
def get_latest_vitals(model_id: Optional[str] = Query(None)):
    """
    Get latest vitals record.
    If model_id provided, get latest for that model.
    Otherwise, get absolute latest.
    """
    try:
        conn = get_db_connection()
        cursor = conn.cursor(row_factory=dict_row)
        
        if model_id:
            query = """
                SELECT time, model_id, fairness, stability, security, privacy, transparency, status, wdag_trace, metrics, sample_size
                FROM model_vitals 
                WHERE model_id = %s
                ORDER BY time DESC 
                LIMIT 1;
            """
            cursor.execute(query, (model_id,))
        else:
            query = """
                SELECT time, model_id, fairness, stability, security, privacy, transparency, status, wdag_trace, metrics, sample_size
                FROM model_vitals 
                ORDER BY time DESC 
                LIMIT 1;
            """
            cursor.execute(query)
        
        result = cursor.fetchone()
        cursor.close()
        conn.close()
        
        if not result:
            return {"status": "no_data"}
        
        return _parse_vitals_record(result)

    except Exception as e:
        raise HTTPException(status_code=500, detail="Backend operation failed; check server configuration.")

@app.get("/api/vitals/history")
def get_vitals_history(
    model_id: Optional[str] = Query(None),
    limit: int = Query(100, ge=1, le=1000),
    hours: int = Query(24, ge=1, le=720)
):
    """
    Get historical vitals records.
    
    Args:
        model_id: Filter by model (optional)
        limit: Number of records to return (1-1000, default 100)
        hours: Look back window in hours (1-720, default 24)
    
    Returns:
        List of vitals records ordered by time DESC
    """
    try:
        conn = get_db_connection()
        cursor = conn.cursor(row_factory=dict_row)
        
        cutoff_time = datetime.now() - timedelta(hours=hours)
        
        if model_id:
            query = """
                SELECT time, model_id, batch_id, fairness, stability, security, privacy, transparency, status, sample_size, metrics
                FROM model_vitals 
                WHERE model_id = %s AND time >= %s
                ORDER BY time DESC 
                LIMIT %s;
            """
            cursor.execute(query, (model_id, cutoff_time, limit))
        else:
            query = """
                SELECT time, model_id, batch_id, fairness, stability, security, privacy, transparency, status, sample_size, metrics
                FROM model_vitals 
                WHERE time >= %s
                ORDER BY time DESC 
                LIMIT %s;
            """
            cursor.execute(query, (cutoff_time, limit))
        
        results = cursor.fetchall()
        cursor.close()
        conn.close()
        
        return [_parse_vitals_record(row) for row in results]

    except Exception as e:
        raise HTTPException(status_code=500, detail="Backend operation failed; check server configuration.")

@app.get("/api/models")
def list_models():
    """
    Get list of all models with latest status.
    """
    try:
        conn = get_db_connection()
        cursor = conn.cursor(row_factory=dict_row)
        
        query = """
            WITH all_models AS (
                SELECT model_id FROM models
                UNION
                SELECT DISTINCT model_id FROM model_vitals
            )
            SELECT
                am.model_id,
                COALESCE(m.model_name, am.model_id) AS model_name,
                COALESCE(m.domain, 'standard') AS domain,
                v.time,
                v.status,
                v.fairness,
                v.stability,
                v.security,
                v.privacy,
                v.transparency,
                v.metrics
            FROM all_models am
            LEFT JOIN models m ON m.model_id = am.model_id
            LEFT JOIN LATERAL (
                SELECT time, status, fairness, stability, security, privacy, transparency, metrics
                FROM model_vitals
                WHERE model_id = am.model_id
                ORDER BY time DESC
                LIMIT 1
            ) v ON TRUE
            ORDER BY am.model_id;
        """
        cursor.execute(query)
        results = cursor.fetchall()
        cursor.close()
        conn.close()
        
        return [_parse_vitals_record(row) for row in results]

    except Exception as e:
        raise HTTPException(status_code=500, detail="Backend operation failed; check server configuration.")


@app.get("/api/shap/history")
def get_shap_history(
    model_id: Optional[str] = Query(None),
    limit: int = Query(200, ge=1, le=2000),
    hours: int = Query(24, ge=1, le=720),
):
    """Return SHAP top-feature history rows for trend and audit views."""
    try:
        conn = get_db_connection()
        cursor = conn.cursor(row_factory=dict_row)
        cutoff_time = datetime.now() - timedelta(hours=hours)

        if model_id:
            cursor.execute(
                """
                SELECT time, model_id, batch_id, feature_name, shap_value
                FROM shap_summary
                WHERE model_id = %s AND time >= %s
                ORDER BY time DESC
                LIMIT %s;
                """,
                (model_id, cutoff_time, limit),
            )
        else:
            cursor.execute(
                """
                SELECT time, model_id, batch_id, feature_name, shap_value
                FROM shap_summary
                WHERE time >= %s
                ORDER BY time DESC
                LIMIT %s;
                """,
                (cutoff_time, limit),
            )

        rows = cursor.fetchall()
        cursor.close()
        conn.close()
        return [dict(r) for r in rows]
    except Exception as e:
        raise HTTPException(status_code=500, detail="Backend operation failed; check server configuration.")


@app.get("/api/nodes/history")
def get_node_status_history(
    model_id: Optional[str] = Query(None),
    node_name: Optional[str] = Query(None),
    limit: int = Query(500, ge=1, le=5000),
    hours: int = Query(24, ge=1, le=720),
):
    """Return node status transitions for WDAG auditability."""
    try:
        conn = get_db_connection()
        cursor = conn.cursor(row_factory=dict_row)
        cutoff_time = datetime.now() - timedelta(hours=hours)

        query = """
            SELECT time, model_id, batch_id, node_name, status
            FROM node_status_history
            WHERE time >= %s
        """
        params: List[Any] = [cutoff_time]

        if model_id:
            query += " AND model_id = %s"
            params.append(model_id)
        if node_name:
            query += " AND node_name = %s"
            params.append(node_name)

        query += " ORDER BY time DESC LIMIT %s"
        params.append(limit)

        cursor.execute(query, tuple(params))
        rows = cursor.fetchall()
        cursor.close()
        conn.close()
        return [dict(r) for r in rows]
    except Exception as e:
        raise HTTPException(status_code=500, detail="Backend operation failed; check server configuration.")


@app.get("/api/heartbeat/latest")
def get_latest_heartbeat(model_id: Optional[str] = Query(None), limit: int = Query(200, ge=1, le=2000)):
    """Return latest heartbeat records for liveness monitoring."""
    try:
        conn = get_db_connection()
        cursor = conn.cursor(row_factory=dict_row)

        if model_id:
            cursor.execute(
                """
                SELECT time, model_id, node_name, alive
                FROM heartbeat_log
                WHERE model_id = %s
                ORDER BY time DESC
                LIMIT %s;
                """,
                (model_id, limit),
            )
        else:
            cursor.execute(
                """
                SELECT time, model_id, node_name, alive
                FROM heartbeat_log
                ORDER BY time DESC
                LIMIT %s;
                """,
                (limit,),
            )

        rows = cursor.fetchall()
        cursor.close()
        conn.close()
        return [dict(r) for r in rows]
    except Exception as e:
        raise HTTPException(status_code=500, detail="Backend operation failed; check server configuration.")

@app.get("/api/stats")
def get_statistics(model_id: Optional[str] = Query(None), hours: int = Query(24)):
    """
    Get aggregate statistics for a model.
    """
    try:
        conn = get_db_connection()
        cursor = conn.cursor(row_factory=dict_row)
        
        cutoff_time = datetime.now() - timedelta(hours=hours)
        
        if model_id:
            query = """
                SELECT 
                    model_id,
                    COUNT(*) as total_records,
                    COUNT(fairness) as fairness_measurements,
                    COUNT(privacy) as privacy_measurements,
                    AVG(fairness) as avg_fairness,
                    AVG(stability) as avg_stability,
                    AVG(security) as avg_security,
                    AVG(privacy) as avg_privacy,
                    AVG(transparency) as avg_transparency,
                    SUM(sample_size) as total_samples,
                    MIN(time) as window_start,
                    MAX(time) as window_end
                FROM model_vitals 
                WHERE model_id = %s AND time >= %s
                GROUP BY model_id;
            """
            cursor.execute(query, (model_id, cutoff_time))
        else:
            query = """
                SELECT 
                    COUNT(*) as total_records,
                    COUNT(fairness) as fairness_measurements,
                    COUNT(privacy) as privacy_measurements,
                    AVG(fairness) as avg_fairness,
                    AVG(stability) as avg_stability,
                    AVG(security) as avg_security,
                    AVG(privacy) as avg_privacy,
                    AVG(transparency) as avg_transparency,
                    SUM(sample_size) as total_samples,
                    MIN(time) as window_start,
                    MAX(time) as window_end
                FROM model_vitals 
                WHERE time >= %s;
            """
            cursor.execute(query, (cutoff_time,))
        
        result = cursor.fetchone()
        cursor.close()
        conn.close()
        
        return dict(result) if result else {}

    except Exception as e:
        raise HTTPException(status_code=500, detail="Backend operation failed; check server configuration.")

def _parse_governance_jsonb(record: dict) -> dict:
    """Parse JSONB columns that psycopg may return as strings."""
    for col in ("decision_json", "report_json", "wdag_status_json", "metrics_json"):
        if isinstance(record.get(col), str):
            try:
                record[col] = json.loads(record[col])
            except (json.JSONDecodeError, TypeError):
                pass
    return record

_GOVERNANCE_COLUMNS = (
    "time, model_id, domain, environment, batch_id, "
    "diagnosis, severity, confidence, recommended_action, verdict, "
    "governance_health, decision_json, report_json, wdag_status_json, metrics_json"
)

@app.get("/api/governance/latest")
def get_latest_governance(model_id: Optional[str] = Query(None)):
    """
    Get latest governance decision record.
    If model_id provided, get latest for that model.
    Otherwise, get absolute latest.
    """
    try:
        conn = get_db_connection()
        cursor = conn.cursor(row_factory=dict_row)

        if model_id:
            query = f"""
                SELECT {_GOVERNANCE_COLUMNS}
                FROM governance_decisions
                WHERE model_id = %s
                ORDER BY time DESC
                LIMIT 1;
            """
            cursor.execute(query, (model_id,))
        else:
            query = f"""
                SELECT {_GOVERNANCE_COLUMNS}
                FROM governance_decisions
                ORDER BY time DESC
                LIMIT 1;
            """
            cursor.execute(query)

        result = cursor.fetchone()
        cursor.close()
        conn.close()

        if not result:
            if model_id:
                return {"model_id": model_id, "data": None}
            return {"status": "no_data"}

        record = _parse_governance_jsonb(dict(result))
        return record

    except Exception as e:
        raise HTTPException(status_code=500, detail="Backend operation failed; check server configuration.")

@app.get("/api/governance/history")
def get_governance_history(
    model_id: Optional[str] = Query(None),
    limit: int = Query(100, ge=1, le=1000),
    hours: int = Query(24, ge=1, le=720),
):
    """
    Get historical governance decision records.

    Args:
        model_id: Filter by model (optional)
        limit: Number of records to return (1-1000, default 100)
        hours: Look back window in hours (1-720, default 24)

    Returns:
        List of governance decision records ordered by time DESC
    """
    try:
        conn = get_db_connection()
        cursor = conn.cursor(row_factory=dict_row)

        cutoff_time = datetime.now() - timedelta(hours=hours)

        if model_id:
            query = f"""
                SELECT {_GOVERNANCE_COLUMNS}
                FROM governance_decisions
                WHERE model_id = %s AND time >= %s
                ORDER BY time DESC
                LIMIT %s;
            """
            cursor.execute(query, (model_id, cutoff_time, limit))
        else:
            query = f"""
                SELECT {_GOVERNANCE_COLUMNS}
                FROM governance_decisions
                WHERE time >= %s
                ORDER BY time DESC
                LIMIT %s;
            """
            cursor.execute(query, (cutoff_time, limit))

        results = cursor.fetchall()
        cursor.close()
        conn.close()

        return [_parse_governance_jsonb(dict(row)) for row in results]

    except Exception as e:
        raise HTTPException(status_code=500, detail="Backend operation failed; check server configuration.")

@app.get("/api/governance/report/latest")
def get_latest_governance_report(model_id: Optional[str] = Query(None)):
    """
    Get the full report_json for the latest governance decision for a model,
    plus time and batch_id for context.
    Returns 404 if no governance decisions exist for the given model_id.
    """
    try:
        conn = get_db_connection()
        cursor = conn.cursor(row_factory=dict_row)

        if model_id:
            query = """
                SELECT time, batch_id, report_json
                FROM governance_decisions
                WHERE model_id = %s
                ORDER BY time DESC
                LIMIT 1;
            """
            cursor.execute(query, (model_id,))
        else:
            query = """
                SELECT time, batch_id, report_json
                FROM governance_decisions
                ORDER BY time DESC
                LIMIT 1;
            """
            cursor.execute(query)

        result = cursor.fetchone()
        cursor.close()
        conn.close()

        if not result:
            detail = f"No governance decisions found for model_id '{model_id}'" if model_id else "No governance decisions found"
            raise HTTPException(status_code=404, detail=detail)

        record = dict(result)
        if isinstance(record.get("report_json"), str):
            try:
                record["report_json"] = json.loads(record["report_json"])
            except (json.JSONDecodeError, TypeError):
                pass

        return record

    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail="Backend operation failed; check server configuration.")

# ===========================================================================
# POST /api/models/register
# ===========================================================================

def _parse_json_field(raw: str, field_name: str) -> Any:
    """
    Parse a JSON string submitted as a multipart form field.
    Returns the parsed Python value.
    Raises HTTPException 422 on parse failure or if value is not the right type.
    """
    try:
        return json.loads(raw)
    except (json.JSONDecodeError, TypeError) as exc:
        raise HTTPException(
            status_code=422,
            detail=f"{field_name} must be valid JSON.",
        )


def _require_json_list(raw: str, field_name: str) -> list:
    """Parse and validate that a form field is a non-null JSON array."""
    parsed = _parse_json_field(raw, field_name)
    if not isinstance(parsed, list):
        raise HTTPException(
            status_code=422,
            detail=f"{field_name} must be a JSON array (e.g. [\"col1\", \"col2\"]).",
        )
    return parsed


def validate_registration_readiness(df, baseline, metadata):
    """Exercise existing inference/SHAP/engine paths; optional vitals may be N/A."""
    Validator.validate_shap_metadata(metadata)
    engine = VitalsEngine(baseline, metadata)
    required = ('gini', 'psi', 'linf', 'ood_score', 'shap_importance')
    for name in required:
        entry = baseline['baseline_summary'][name]
        if entry.get('status') == 'unavailable' or not all(
                isinstance(entry.get(k), (int, float)) and np.isfinite(entry[k]) for k in ('mean', 'std')):
            raise ValueError('Required baseline evidence unavailable')
    if baseline['baseline_summary']['shap_importance'].get('semantics') != SHAPExplainability.SEMANTICS:
        raise ValueError('Incompatible SHAP baseline semantics')
    if baseline['baseline_summary']['psi'].get('semantics') != PSI.SEMANTICS:
        raise ValueError('Incompatible PSI baseline semantics')
    for name in metadata['numerical_features']:
        reference = np.asarray(baseline['distributions']['numerical'][name], dtype=float)
        if reference.size == 0 or not np.isfinite(reference).all():
            raise ValueError('Numerical reference evidence unavailable')
    representative = df.head(100)
    cache = {}
    bundle = _get_model_bundle('registration-readiness', metadata, metadata['feature_columns'], bundle_cache=cache)
    if not any(callable(getattr(bundle['model'], method, None)) for method in ('predict', 'predict_proba', 'decision_function')):
        raise ValueError('Unsupported prediction interface')
    if bundle['preprocessor'] is None and hasattr(bundle['model'], 'feature_names_in_'):
        if list(bundle['model'].feature_names_in_) != metadata['feature_columns']:
            raise ValueError('Model feature order differs from configured feature_columns')
    prediction = np.asarray(bundle['predict_fn'](representative[metadata['feature_columns']]), dtype=float)
    if prediction.shape != (len(representative),) or not np.isfinite(prediction).all():
        raise ValueError('Representative inference must produce one finite prediction per row')
    if metadata['prediction_type'] in {'binary', 'probability'} and ((prediction < 0) | (prediction > 1)).any():
        raise ValueError('Bounded favourable outcomes required for binary/probability models')
    shap = compute_shap_for_batch(representative, metadata, 'registration-readiness', bundle_cache=cache)
    if not shap['available']:
        raise ValueError('Representative SHAP failed')
    engine.metadata = dict(metadata, shap_values=shap['shap_values'])
    evaluated = engine.compute_batch(representative)['metrics']
    if any(evaluated[name].get('availability') != 'AVAILABLE' for name in required):
        raise ValueError('Representative required metrics unavailable')


@app.post("/api/models/register", status_code=201, dependencies=[Depends(authorize_registration)])
async def register_model(
    # ---- required identity / config fields ----
    model_id: str = Form(...),
    model_name: str = Form(...),
    domain: str = Form(...),
    prediction_type: str = Form(...),
    # ---- feature column arrays (JSON-encoded strings) ----
    feature_columns: str = Form(...),
    numerical_features: str = Form(...),
    categorical_features: str = Form(...),
    quasi_identifier_columns: str = Form(...),
    # ---- optional metadata ----
    protected_attributes: Optional[str] = Form(None),
    model_version: str = Form("v1"),
    prediction_column: str = Form("prediction"),
    # ---- file uploads ----
    model_file: UploadFile = File(...),
    historical_data_file: UploadFile = File(...),
    preprocessor_file: Optional[UploadFile] = File(None),
    shap_background_file: Optional[UploadFile] = File(None),
):
    """
    POST /api/models/register

    Register a new model for monitoring via the production baseline pipeline.

    Architecture::

        multipart/form-data
          |
          v
        dbapi.py  (this endpoint)
          |
          +--> artifact_storage.save_model_artifact()         (Task 1)
          +--> artifact_storage.save_preprocessor_artifact()  (Task 1, optional)
          +--> artifact_storage.save_background_artifact()    (required SHAP)
          |
          +--> baseline_initializer.build_metadata()
          +--> baseline_initializer.compute_baseline()
          +--> baseline_initializer.save_baseline_to_db()
                         |
                         v
                    PostgreSQL
                         |
                         v
                  existing worker pipeline (unchanged)

    Returns HTTP 201 on success, 409 on duplicate model_id, 422 on
    validation errors, 401 on unauthorized requests, and 503 when unavailable.
    """

    # -----------------------------------------------------------------------
    # 1. Basic string validation
    # -----------------------------------------------------------------------
    if not model_id or not model_id.strip():
        raise HTTPException(status_code=422, detail="model_id is required.")
    model_id = model_id.strip()

    if not model_name or not model_name.strip():
        raise HTTPException(status_code=422, detail="model_name is required.")
    model_name = model_name.strip()

    # -----------------------------------------------------------------------
    # 2. Enum validation
    # -----------------------------------------------------------------------
    if domain not in _VALID_DOMAINS:
        raise HTTPException(
            status_code=422,
            detail=(
                f"Invalid domain {domain!r}. "
                f"Valid options are: {', '.join(sorted(_VALID_DOMAINS))}."
            ),
        )

    if prediction_type not in _VALID_PREDICTION_TYPES:
        raise HTTPException(
            status_code=422,
            detail=(
                f"Invalid prediction_type {prediction_type!r}. "
                f"Valid options are: {', '.join(sorted(_VALID_PREDICTION_TYPES))}."
            ),
        )

    # -----------------------------------------------------------------------
    # 3. Parse JSON array fields
    # -----------------------------------------------------------------------
    feature_cols = _require_json_list(feature_columns, "feature_columns")
    num_features = _require_json_list(numerical_features, "numerical_features")
    cat_features = _require_json_list(categorical_features, "categorical_features")
    quasi_ids = _require_json_list(quasi_identifier_columns, "quasi_identifier_columns")

    if not feature_cols:
        raise HTTPException(status_code=422, detail="feature_columns must not be empty.")

    # An explicit empty list disables the optional privacy proxy; no synthetic IDs.

    # -----------------------------------------------------------------------
    # 4. Parse optional protected_attributes
    # -----------------------------------------------------------------------
    parsed_protected: Optional[Dict[str, Any]] = None
    if protected_attributes:
        parsed_protected = _parse_json_field(protected_attributes, "protected_attributes")
        if not isinstance(parsed_protected, dict):
            raise HTTPException(
                status_code=422,
                detail="protected_attributes must be a JSON object.",
            )
        if "type" not in parsed_protected:
            raise HTTPException(
                status_code=422,
                detail="protected_attributes must have a 'type' field.",
            )
        if parsed_protected.get("type") not in ("categorical", "one_hot"):
            raise HTTPException(
                status_code=422,
                detail="protected_attributes.type must be 'categorical' or 'one_hot'.",
            )
        if not isinstance(parsed_protected.get("columns"), list):
            raise HTTPException(
                status_code=422,
                detail="protected_attributes.columns must be a list.",
            )

    # Validate required configuration before touching artifacts or the database.
    for name, columns in [('feature_columns', feature_cols), ('numerical_features', num_features),
                          ('categorical_features', cat_features), ('quasi_identifier_columns', quasi_ids)]:
        if any(not isinstance(c, str) or not c.strip() for c in columns) or len(set(columns)) != len(columns):
            raise HTTPException(422, f'{name} must contain unique nonempty column names.')
    if not num_features or not set(num_features + cat_features).issubset(feature_cols):
        raise HTTPException(422, 'numerical_features must be nonempty; numerical/categorical features must belong to feature_columns.')
    if shap_background_file is None:
        raise HTTPException(422, 'shap_background_file is required for monitoring readiness.')
    try:
        model_id = _sanitize_component(model_id, 'model_id')
        model_version = _sanitize_component(model_version, 'model_version')
    except ArtifactPathError:
        raise HTTPException(422, 'model_id/model_version must contain only letters, numbers, underscores or hyphens.') from None

    uploads = {}
    for field, upload in [('model_file', model_file), ('historical_data_file', historical_data_file),
                          ('preprocessor_file', preprocessor_file), ('shap_background_file', shap_background_file)]:
        if upload is None:
            continue
        content = await upload.read(MAX_ARTIFACT_SIZE_MB * 1024 * 1024 + 1)
        if not content or len(content) > MAX_ARTIFACT_SIZE_MB * 1024 * 1024:
            raise HTTPException(422, f'{field} must be nonempty and within MAX_ARTIFACT_SIZE_MB.')
        uploads[field] = content
    try:
        df = pd.read_csv(io.BytesIO(uploads['historical_data_file']))
    except Exception:
        raise HTTPException(422, 'historical_data_file must be a valid CSV.') from None
    if len(df) < 10:
        raise HTTPException(422, 'historical_data_file requires at least 10 representative rows.')
    metadata = build_metadata(df, feature_cols, prediction_column, domain, prediction_type,
                              num_features, cat_features, parsed_protected, quasi_ids)
    metadata.update(model_version=model_version, model_name=model_name, shap_explainer_type='auto')
    try:
        Validator.validate_batch(df, feature_cols, prediction_column,
            parsed_protected if prediction_type in {'binary', 'probability'} else None,
            quasi_ids, num_features, cat_features, domain, allow_insufficient_optional_evidence=True)
    except Exception:
        raise HTTPException(422, 'Historical schema/data is incompatible; verify configured columns, finite numerical values and predictions.') from None

    owned_directory = None
    prepared = False
    try:
        with registration_transaction(model_id) as connection:
            # Exclusive directory ownership also protects pre-existing orphan files.
            os.makedirs(ARTIFACT_STORAGE_ROOT, exist_ok=True)
            candidate = os.path.join(ARTIFACT_STORAGE_ROOT, model_id)
            try:
                os.mkdir(candidate)
            except FileExistsError:
                raise DuplicateRegistrationError('Model artifacts already exist; operator review required.') from None
            owned_directory = candidate
            metadata['model_artifact_path'] = save_model_artifact(
                model_id, model_version, uploads['model_file'], model_file.filename or 'model.joblib')
            if preprocessor_file is not None:
                metadata['preprocessor_artifact_path'] = save_preprocessor_artifact(
                    model_id, model_version, uploads['preprocessor_file'], preprocessor_file.filename or 'preprocessor.joblib')
            metadata['shap_background_path'] = save_background_artifact(
                model_id, model_version, uploads['shap_background_file'], shap_background_file.filename or 'background.csv')
            try:
                baseline = compute_baseline(df, metadata)
                validate_registration_readiness(df, baseline, metadata)
            except Exception:
                raise HTTPException(422, 'Model is not monitoring-ready: verify fitted prediction interface, feature/preprocessor compatibility, SHAP background and genuine current baseline evidence.') from None
            # Issuance happens only after readiness succeeds. Never persist the raw key.
            raw_api_key = generate_api_key()
            save_baseline_to_db(model_id, model_name, domain, model_version, baseline, metadata,
                                hash_api_key(raw_api_key), connection=connection)
            prepared = True
        return {
            'model_id': model_id, 'api_key': raw_api_key, 'status': 'registered',
            'baseline_computed': True, 'baseline_metrics': list(baseline['baseline_summary']),
            'numerical_distributions_populated': True, 'model_version': model_version,
            'artifact_paths': {'model': metadata['model_artifact_path'],
                'preprocessor': metadata.get('preprocessor_artifact_path'),
                'shap_background': metadata['shap_background_path']},
        }
    except (DuplicateRegistrationError, psycopg.errors.UniqueViolation):
        raise HTTPException(409, 'Model ID or artifacts already exist, or registration is in progress.') from None
    except ArtifactStorageError:
        raise HTTPException(422, 'Artifact rejected: verify file name, supported extension, size and trusted valid contents.') from None
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(503, 'Registration could not be completed; check server configuration and model status before retrying.') from None
    finally:
        if owned_directory and not prepared:
            # Only this attempt can own this newly created directory.
            try:
                shutil.rmtree(owned_directory)
            except OSError:
                logger.error('Registration artifact cleanup failed; operator reconciliation required.')
        # A commit acknowledgement failure after preparation is ambiguous. Retain
        # owned artifacts for operator reconciliation rather than break a commit.



# ===========================================================================
# GET /api/models/{model_id}/status
# ===========================================================================

@app.get("/api/models/{model_id}/status")
def get_model_status(model_id: str):
    """
    GET /api/models/{model_id}/status

    Returns whether the model is registered and ready for monitoring.

    ``distributions_available`` is True only when model_baselines contains
    real, non-empty numerical distribution data -- not merely because a row
    exists.
    """
    try:
        conn = get_db_connection()
        cursor = conn.cursor(row_factory=dict_row)

        # Fetch registration record
        cursor.execute(
            """
            SELECT
                m.model_id,
                m.model_name,
                m.domain,
                m.created_at,
                mb.version,
                mb.metadata
            FROM models m
            JOIN model_baselines mb ON mb.model_id = m.model_id
            WHERE m.model_id = %s;
            """,
            (model_id,),
        )
        row = cursor.fetchone()

        if row is None:
            # Model might exist only in models table but not baselines, or not at all
            cursor.execute(
                "SELECT model_id FROM models WHERE model_id = %s;",
                (model_id,),
            )
            if cursor.fetchone() is None:
                cursor.close()
                conn.close()
                raise HTTPException(
                    status_code=404,
                    detail=f"Model {model_id!r} is not registered.",
                )
            # Registered in models table but no baseline yet
            cursor.close()
            conn.close()
            return {
                "model_id": model_id,
                "registered": True,
                "baseline_ready": False,
                "distributions_available": False,
            }

        record = dict(row)
        raw_meta = record.get("metadata", {})
        if isinstance(raw_meta, str):
            try:
                raw_meta = json.loads(raw_meta)
            except Exception:
                raw_meta = {}

        # Check whether numerical distributions are actually populated.
        # Query the baseline JSONB column directly to inspect distributions.
        cursor.execute(
            """
            SELECT
                baseline -> 'distributions' -> 'numerical' AS numerical_dist,
                baseline -> 'baseline_summary' -> 'psi' ->> 'semantics' AS psi_semantics
            FROM model_baselines
            WHERE model_id = %s;
            """,
            (model_id,),
        )
        dist_row = cursor.fetchone()
        cursor.close()
        conn.close()

        distributions_available = False
        if dist_row:
            num_dist = dist_row["numerical_dist"]
            if isinstance(num_dist, str):
                try:
                    num_dist = json.loads(num_dist)
                except Exception:
                    num_dist = {}
            if isinstance(num_dist, dict):
                distributions_available = any(
                    isinstance(v, list) and len(v) > 0
                    for v in num_dist.values()
                )

        return {
            "model_id": record["model_id"],
            "registered": True,
            "baseline_ready": bool(dist_row and dist_row["psi_semantics"] == PSI.SEMANTICS and distributions_available),
            "model_name": record.get("model_name"),
            "domain": record.get("domain"),
            "version": record.get("version"),
            "prediction_type": raw_meta.get("prediction_type"),
            "feature_columns": raw_meta.get("feature_columns"),
            "numerical_features": raw_meta.get("numerical_features"),
            "artifact_paths": {
                "model": raw_meta.get("model_artifact_path"),
                "preprocessor": raw_meta.get("preprocessor_artifact_path"),
                "shap_background": raw_meta.get("shap_background_path"),
            },
            "distributions_available": distributions_available,
            "registered_at": record.get("created_at"),
        }

    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail="Backend operation failed; check server configuration.")


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8002)
