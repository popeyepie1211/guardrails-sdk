#!/usr/bin/env python
"""
setup_database.py

Initialize TimescaleDB tables for Guardrail AI.

Usage:
    python setup_database.py

Environment Variables:
    DB_USER: PostgreSQL user (required)
    DB_PASSWORD: PostgreSQL password
    DB_HOST: PostgreSQL host (required)
    DB_PORT: PostgreSQL port (required)
    DB_NAME: PostgreSQL database (required)
"""

import os
import sys
from pathlib import Path
from guardrail_ai.core.database import connect_database
import psycopg
import logging

logging.basicConfig(level=logging.INFO, format='%(asctime)s [%(levelname)s] %(message)s')
logger = logging.getLogger(__name__)

# Configuration
DB_USER = os.getenv('DB_USER')
DB_PASSWORD = os.getenv('DB_PASSWORD')
DB_HOST = os.getenv('DB_HOST')
DB_PORT = os.getenv('DB_PORT')
DB_NAME = os.getenv('DB_NAME')

def setup_database():
    """Create tables in PostgreSQL/TimescaleDB."""
    
    logger.info("Connecting to the configured PostgreSQL database...")
    
    try:
        conn = connect_database(dict(DB_USER=DB_USER, DB_PASSWORD=DB_PASSWORD, DB_HOST=DB_HOST,
                                    DB_PORT=DB_PORT, DB_NAME=DB_NAME))
        conn.autocommit = True
        cursor = conn.cursor()
        
        # Enable TimescaleDB extension
        logger.info("📦 Creating TimescaleDB extension...")
        cursor.execute("CREATE EXTENSION IF NOT EXISTS timescaledb CASCADE;")
        logger.info("✅ TimescaleDB extension ready")
        
        # Create model_vitals hypertable
        logger.info("📊 Creating model_vitals table...")
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS model_vitals (
                time TIMESTAMPTZ NOT NULL,
                model_id TEXT NOT NULL,
                fairness DOUBLE PRECISION,
                stability DOUBLE PRECISION NOT NULL,
                security DOUBLE PRECISION NOT NULL,
                privacy DOUBLE PRECISION,
                transparency DOUBLE PRECISION NOT NULL,
                status TEXT NOT NULL CHECK (status IN ('normal','warning','critical')),
                wdag_trace JSONB NOT NULL,
                metrics JSONB NOT NULL,
                batch_id TEXT,
                sample_size INTEGER NOT NULL DEFAULT 0
            );
        """)
        logger.info("✅ model_vitals table created")
        
        # Create hypertable
        logger.info("⏰ Converting to hypertable...")
        cursor.execute("""
            SELECT create_hypertable('model_vitals', 'time', if_not_exists => TRUE);
        """)
        logger.info("✅ Hypertable created")
        
        # Create indexes
        logger.info("🔍 Creating indexes...")
        cursor.execute("""
            CREATE INDEX IF NOT EXISTS idx_model_vitals_model_time
            ON model_vitals (model_id, time DESC);
        """)
        logger.info("✅ Index created")

        # Create model registry table
        logger.info("🧩 Creating models table...")
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS models (
                model_id TEXT PRIMARY KEY,
                model_name TEXT NOT NULL,
                domain TEXT NOT NULL,
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            );
        """)
        logger.info("✅ models table created")
        
        # Create per-model API-key hashes for ingestion authentication.
        # Raw API keys are never stored.
        logger.info("Creating model_api_keys table...")
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS model_api_keys (
                model_id TEXT PRIMARY KEY REFERENCES models(model_id) ON DELETE CASCADE,
                api_key_hash TEXT NOT NULL,
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            );
        """)
        logger.info("model_api_keys table created")

        # Create model_baselines table
        logger.info("📋 Creating model_baselines table...")
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS model_baselines (
                model_id TEXT PRIMARY KEY,
                baseline JSONB NOT NULL,
                metadata JSONB NOT NULL,
                version TEXT NOT NULL,
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            );
        """)
        logger.info("✅ model_baselines table created")

        # Create SHAP summary table (top-k feature summaries per batch)
        logger.info("📈 Creating shap_summary table...")
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS shap_summary (
                time TIMESTAMPTZ NOT NULL,
                model_id TEXT NOT NULL,
                batch_id TEXT NOT NULL,
                feature_name TEXT NOT NULL,
                shap_value DOUBLE PRECISION NOT NULL
            );
        """)
        cursor.execute("""
            SELECT create_hypertable('shap_summary', 'time', if_not_exists => TRUE);
        """)
        cursor.execute("""
            CREATE INDEX IF NOT EXISTS idx_shap_summary_model_time
            ON shap_summary (model_id, time DESC);
        """)
        logger.info("✅ shap_summary table created")

        # Create node status history table
        logger.info("🕸️ Creating node_status_history table...")
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS node_status_history (
                time TIMESTAMPTZ NOT NULL,
                model_id TEXT NOT NULL,
                batch_id TEXT NOT NULL,
                node_name TEXT NOT NULL,
                status TEXT NOT NULL
            );
        """)
        cursor.execute("""
            SELECT create_hypertable('node_status_history', 'time', if_not_exists => TRUE);
        """)
        cursor.execute("""
            CREATE INDEX IF NOT EXISTS idx_node_status_model_time
            ON node_status_history (model_id, time DESC);
        """)
        logger.info("✅ node_status_history table created")

        # Create heartbeat log table (optional observability)
        logger.info("💓 Creating heartbeat_log table...")
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS heartbeat_log (
                time TIMESTAMPTZ NOT NULL,
                model_id TEXT NOT NULL,
                node_name TEXT NOT NULL,
                alive BOOLEAN NOT NULL DEFAULT TRUE
            );
        """)
        cursor.execute("""
            SELECT create_hypertable('heartbeat_log', 'time', if_not_exists => TRUE);
        """)
        cursor.execute("""
            CREATE INDEX IF NOT EXISTS idx_heartbeat_model_time
            ON heartbeat_log (model_id, time DESC);
        """)
        logger.info("✅ heartbeat_log table created")
        
        # Create raw_inference_events (optional, for replay/debug)
        logger.info("📝 Creating raw_inference_events table...")
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS raw_inference_events (
                time TIMESTAMPTZ NOT NULL,
                model_id TEXT NOT NULL,
                batch_id TEXT NOT NULL,
                payload JSONB NOT NULL
            );
        """)
        logger.info("✅ raw_inference_events table created")
        
        # Create hypertable for events
        logger.info("⏰ Converting events to hypertable...")
        cursor.execute("""
            SELECT create_hypertable('raw_inference_events', 'time', if_not_exists => TRUE);
        """)
        logger.info("✅ Events hypertable created")

        # Create governance_decisions table (Digital Judge output)
        logger.info("⚖️ Creating governance_decisions table...")
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS governance_decisions (
                time TIMESTAMPTZ NOT NULL,
                model_id TEXT NOT NULL,
                domain TEXT NOT NULL,
                environment TEXT NOT NULL,
                batch_id TEXT NOT NULL,
                diagnosis TEXT,
                severity TEXT,
                confidence DOUBLE PRECISION,
                recommended_action TEXT,
                verdict TEXT,
                governance_health TEXT,
                decision_json JSONB NOT NULL,
                report_json JSONB NOT NULL,
                wdag_status_json JSONB NOT NULL,
                metrics_json JSONB NOT NULL
            );
        """)
        cursor.execute("""
            SELECT create_hypertable('governance_decisions', 'time', if_not_exists => TRUE, migrate_data => TRUE);
        """)
        cursor.execute("""
            CREATE INDEX IF NOT EXISTS idx_governance_model_time
            ON governance_decisions (model_id, time DESC);
        """)
        cursor.execute("""
            CREATE INDEX IF NOT EXISTS idx_governance_batch
            ON governance_decisions (batch_id);
        """)
        logger.info("✅ governance_decisions table created")

        # Shared idempotent DDL; never create competing ledger definitions.
        cursor.execute((Path(__file__).parent / 'migrations' / '002_batch_processing.sql').read_text(encoding='utf-8'))

        # Retention policies
        logger.info("🧹 Applying retention policies...")
        cursor.execute("""
            SELECT add_retention_policy('model_vitals', INTERVAL '90 days', if_not_exists => TRUE);
        """)
        cursor.execute("""
            SELECT add_retention_policy('shap_summary', INTERVAL '90 days', if_not_exists => TRUE);
        """)
        cursor.execute("""
            SELECT add_retention_policy('raw_inference_events', INTERVAL '30 days', if_not_exists => TRUE);
        """)
        cursor.execute("""
            SELECT add_retention_policy('heartbeat_log', INTERVAL '30 days', if_not_exists => TRUE);
        """)

        logger.info("✅ Retention policies applied")
        
        cursor.close()
        conn.close()
        
        logger.info("\n✅ ✅ ✅ Database setup complete! ✅ ✅ ✅")
        logger.info("\nTables created:")
        logger.info("  - model_vitals (hypertable)")
        logger.info("  - models")
        logger.info("  - model_api_keys")
        logger.info("  - model_baselines")
        logger.info("  - shap_summary (hypertable)")
        logger.info("  - node_status_history (hypertable)")
        logger.info("  - heartbeat_log (hypertable)")
        logger.info("  - raw_inference_events (hypertable)")
        logger.info("  - governance_decisions (hypertable)")
        logger.info("\nYou can now run:")
        logger.info("  - worker_auditor.py (pulls from Redis and writes to model_vitals)")
        logger.info("  - dbapi.py (serves vitals to dashboard)")
        
        return True
        
    except (psycopg.Error, RuntimeError):
        logger.error("Database setup failed; check configuration and availability.")
        return False
    finally:
        try:
            cursor.close()
            conn.close()
        except:
            pass

if __name__ == "__main__":
    success = setup_database()
    sys.exit(0 if success else 1)
