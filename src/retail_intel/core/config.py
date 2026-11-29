"""Configuration module for Retail Competitor Intelligence Platform."""

import os
import re
from enum import Enum
from pathlib import Path
from typing import Dict, Optional

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class ExecutionMode(str, Enum):
    """Supported infrastructure runtime modes."""
    OPEN_STACK = "open_stack"
    GCP = "gcp"


class AuthMode(str, Enum):
    """How the API identifies a caller (see api/auth.py)."""
    OIDC = "oidc"
    DEMO = "demo"


def _resolve_base_dir() -> Path:
    """Resolves project root directory robustly in both installed and dev modes."""
    # Honour explicit env override first (useful in containers)
    env_override = os.environ.get("RETAIL_INTEL_BASE_DIR")
    if env_override:
        return Path(env_override).resolve()
    # Walk up from this file: src/retail_intel/core/config.py → project root
    return Path(__file__).resolve().parent.parent.parent.parent


class AppSettings(BaseSettings):
    """Application-wide settings with environment overrides."""
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # General
    app_name: str = "RetailCompIntelAgentic"
    app_env: str = "development"
    log_level: str = "INFO"
    execution_mode: ExecutionMode = ExecutionMode.OPEN_STACK

    # Network / API
    host: str = "0.0.0.0"
    port: int = 8000
    workers: int = 1

    # CORS — comma-separated list of allowed origins (never use "*" with credentials)
    allowed_origins: str = "http://localhost:3000,http://localhost:8000"

    # Decision Boundaries (Four-tier hybrid split: rules, ML, agents, human review)
    auto_commit_threshold: float = 0.92
    agentic_escalation_threshold: float = 0.65
    reject_threshold: float = 0.40

    # Multimodal Weights: alpha*text + beta*vis + gamma*attr
    default_weight_textual: float = 0.45
    default_weight_visual: float = 0.35
    default_weight_attributes: float = 0.20

    # Category-specific multimodal weight calibration
    category_weights: Dict[str, Dict[str, float]] = Field(default_factory=lambda: {
        "apparel": {"alpha": 0.25, "beta": 0.55, "gamma": 0.20},
        "electronics": {"alpha": 0.35, "beta": 0.25, "gamma": 0.40},
        "grocery": {"alpha": 0.40, "beta": 0.20, "gamma": 0.40},
        "hardware": {"alpha": 0.20, "beta": 0.20, "gamma": 0.60},
        "furniture": {"alpha": 0.30, "beta": 0.45, "gamma": 0.25},
    })

    # MLOps Drift Tolerances
    psi_warning_threshold: float = 0.10
    psi_critical_threshold: float = 0.25
    wasserstein_drift_threshold: float = 0.18
    page_hinkley_threshold: float = 50.0

    # LLM & Agentic AI Settings
    gemini_api_key: Optional[str] = None
    gemini_model: str = ""                # required with a key; no default, because model names are retired
    llm_timeout_seconds: float = Field(default=10.0, gt=0, le=120)
    llm_max_attempts: int = Field(default=2, ge=1, le=5)
    llm_max_output_tokens: int = Field(default=512, ge=64, le=8192)
    llm_max_calls_per_hour: int = Field(default=100, ge=0)    # per tenant and server process
    # Domains that listing URLs and tool destinations may use, comma-separated; subdomains are included.
    # The default, the reserved ".example" domain, covers the demo catalog only.
    tool_allowed_domains: str = "example"
    agent_max_iterations: int = 6

    # Collection worker and partner feeds
    feed_allowed_hosts: str = ""          # comma-separated hosts that feeds may use; empty means no feed
    feed_allow_local_http: bool = False   # tests only: http to an allowed host, never with APP_ENV=production
    feed_timeout_seconds: float = Field(default=20.0, gt=0, le=120)
    collection_max_attempts: int = Field(default=4, ge=1, le=20)
    collection_backoff_seconds: float = Field(default=30.0, ge=0, le=3600)
    collection_lease_seconds: int = Field(default=300, ge=10, le=3600)
    collection_max_pages: int = Field(default=500, ge=1, le=10000)
    collection_poll_seconds: float = Field(default=5.0, gt=0, le=3600)
    agent_step_budget: int = 10

    # Storage & Persistence
    database_url: str = "sqlite:///./data/retail_intel.db"
    vector_dimension: int = 64
    redis_url: str = "redis://localhost:6379/0"

    # Authentication. The default refuses to start until an identity provider is configured.
    auth_mode: AuthMode = AuthMode.OIDC
    oidc_issuer: str = ""
    oidc_audience: str = ""
    oidc_jwks_url: str = ""
    oidc_tenant_claim: str = "tenant_id"
    oidc_roles_claim: str = "roles"
    oidc_role_map: Dict[str, str] = Field(default_factory=dict)  # provider value -> application role

    # Governed domain layer (observations, audit, recommendation workflow)
    tenant_id: str = "demo"                    # default tenant, and the only tenant of demo mode
    additional_tenant_ids: str = ""            # comma-separated; each tenant has separate data
    observation_db_path: str = ":memory:"      # set to a file path to persist observations/recommendations
    writes_enabled: bool = False                # downstream writes stay OFF; no write integration ships by default
    min_gross_margin_pct: float = 10.0          # policy floor, % of price
    max_price_change_pct: float = 30.0          # policy bound on a single proposed change
    economics_max_age_days: int = Field(default=90, ge=1, le=3650)  # older sales and cost periods are not used

    # Local storage directory for file-backed provider
    local_storage_dir: str = "./data/payload_store"

    # GCP Cloud Resource Configuration (Active when execution_mode == GCP)
    gcp_pubsub_topic_ingestion: str = "projects/retail-intel/topics/competitor-raw-ingest"
    gcp_pubsub_topic_alerts: str = "projects/retail-intel/topics/merch-action-alerts"
    gcp_bigquery_dataset: str = "retail_competitive_intelligence"
    gcp_spanner_instance: str = "retail-graph-instance"
    gcp_spanner_database: str = "retail-knowledge-graph"
    gcp_gcs_bucket_payloads: str = "retail-intel-raw-payloads-lake"

    @property
    def base_dir(self) -> Path:
        return _resolve_base_dir()

    @property
    def internal_catalog_path(self) -> Path:
        return self.base_dir / "data" / "internal_catalog.json"

    @property
    def competitor_catalog_path(self) -> Path:
        return self.base_dir / "data" / "competitor_catalog.json"

    @property
    def golden_benchmark_path(self) -> Path:
        return self.base_dir / "data" / "golden_benchmark_set.json"

    @property
    def tenant_ids(self) -> list[str]:
        extra = [t.strip() for t in self.additional_tenant_ids.split(",") if t.strip()]
        ids = list(dict.fromkeys([self.tenant_id, *extra]))
        # A tenant ID becomes part of file names, so the character set is strict.
        bad = [t for t in ids if not re.fullmatch(r"[a-z0-9_-]{1,64}", t)]
        if bad:
            raise ValueError(f"Tenant IDs may use a-z, 0-9, '_' and '-' only: {bad}")
        return ids

    @property
    def feed_hosts(self) -> list[str]:
        return [h.strip().lower() for h in self.feed_allowed_hosts.split(",") if h.strip()]

    @property
    def approved_url_domains(self) -> list[str]:
        return [d.strip().lower().strip(".") for d in self.tool_allowed_domains.split(",") if d.strip(". ")]

    @property
    def allowed_origins_list(self) -> list[str]:
        return [o.strip() for o in self.allowed_origins.split(",") if o.strip()]


settings = AppSettings()
