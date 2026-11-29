"""FastAPI Application Entrypoint: lifespan management, catalog pre-loading, and route mounting."""

import asyncio
import json
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Dict, List

from fastapi import Depends, FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles
from jinja2 import Environment, FileSystemLoader

from retail_intel.core.config import settings
from retail_intel.core.logging import configure_logging, get_logger
from retail_intel.api.auth import DemoAuthenticator, authenticate, build_authenticator
from retail_intel.api.middleware import CorrelationIDMiddleware
from retail_intel.api.schemas import HealthResponse
from retail_intel.data_engineering.ingestion.ingestion_pipeline import IngestionPipeline
from retail_intel.data_engineering.normalization.normalization_pipeline import (
    NormalizationPipeline, NormalizedProductRecord,
)
from retail_intel.data_engineering.feature_store.feature_store import FeatureStore
from retail_intel.data_engineering.stream.stream_broker import StreamBroker
from retail_intel.datascience.tier1_rules.deterministic_engine import DeterministicRuleEngine
from retail_intel.datascience.tier2_ml.bi_encoder import BiEncoderCandidateRetriever
from retail_intel.datascience.tier2_ml.cross_encoder import CrossEncoderScorer
from retail_intel.datascience.tier2_ml.anomaly_detector import PricingAnomalyDetector
from retail_intel.agents.tools.tool_registry import ToolRegistry
from retail_intel.agents.supervisor import SupervisorAgent
from retail_intel.hitl.review_queue import HITLReviewQueue
from retail_intel.metrics.engine import MetricsEngine
from retail_intel.mlops.drift_radar import DriftRadar

from retail_intel.api.routes.intelligence import router as intelligence_router
from retail_intel.api.routes.catalog import router as catalog_router
from retail_intel.api.routes.metrics import router as metrics_router
from retail_intel.api.routes.drift import router as drift_router
from retail_intel.api.routes.hitl import router as hitl_router
from retail_intel.api.routes.graph import router as graph_router
from retail_intel.api.routes.pipelines import router as pipelines_router
from retail_intel.api.routes.recommendations import router as recommendations_router
from retail_intel.api.routes.chaos import router as chaos_router
from retail_intel.api.routes.governance import router as governance_router
from decimal import Decimal
from retail_intel.domain.audit import AuditLog
from retail_intel.domain.recommendations import PolicyConfig, PolicyEngine, RecommendationWorkflow
from retail_intel.domain.sources import SourceRegistry
from retail_intel.domain.store import ObservationStore

configure_logging(settings.log_level)
logger = get_logger("api.main")


def _observation_db_path(tenant_id: str) -> str:
    """Each tenant has its own database. The default tenant keeps the configured path."""
    path = settings.observation_db_path
    if path == ":memory:" or tenant_id == settings.tenant_id:
        return path
    p = Path(path)
    return str(p.with_name(f"{p.stem}.{tenant_id}{p.suffix}"))


class ApplicationState:
    """
    The service context of one tenant: catalogs, vector index, knowledge graph, review queue,
    metrics, observations, audit log, sources and recommendations. Nothing here is shared between
    tenants. Each FastAPI worker process owns its own instances in app.state.tenants.
    """
    def __init__(self, tenant_id: str = settings.tenant_id):
        self.tenant_id = tenant_id
        self.chaos_events: List[Dict[str, Any]] = []
        self.internal_raw_list: List[Dict[str, Any]] = []
        self.competitor_raw_list: List[Dict[str, Any]] = []
        self.competitor_raw_dict: Dict[str, Dict[str, Any]] = {}
        self.internal_dict: Dict[str, NormalizedProductRecord] = {}
        self.internal_records: List[NormalizedProductRecord] = []

        # Service instances — initialised in lifespan to respect async context
        self.normalizer = NormalizationPipeline()
        self.ingestion_pipeline = IngestionPipeline(tenant_id=tenant_id)
        self.feature_store = FeatureStore()
        self.stream_broker = StreamBroker()
        self.rule_engine = DeterministicRuleEngine()
        self.bi_encoder = BiEncoderCandidateRetriever(self.feature_store)
        self.cross_encoder = CrossEncoderScorer()
        self.anomaly_detector = PricingAnomalyDetector()
        self.tools = ToolRegistry()
        self.supervisor = SupervisorAgent(self.tools)
        self.hitl_queue = HITLReviewQueue()
        self.metrics_engine = MetricsEngine()
        self.drift_radar = DriftRadar()

        # Governed domain layer: immutable observations, hash-chained audit, recommendation lifecycle.
        self.observations = ObservationStore(_observation_db_path(tenant_id))
        self.audit_log = AuditLog(sink=self.observations)      # append-only table, hash-chained
        self.source_registry = SourceRegistry()
        self.workflow = RecommendationWorkflow(
            audit=self.audit_log,
            policy=PolicyEngine(PolicyConfig(
                min_margin_pct=Decimal(str(settings.min_gross_margin_pct)),
                max_change_pct=Decimal(str(settings.max_price_change_pct)),
            )),
            store=self.observations,
            integration=None,                      # no write integration is shipped (ADR-007)
            writes_enabled=settings.writes_enabled,
        )


async def load_tenant_states() -> Dict[str, ApplicationState]:
    """Builds one isolated service context per tenant. Each loads its own copy of the bundled demo catalogs."""
    loop = asyncio.get_event_loop()

    def _load_json(path: Path) -> list:
        if not path.exists():
            return []
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)

    states: Dict[str, ApplicationState] = {}
    for tenant_id in settings.tenant_ids:
        state = ApplicationState(tenant_id)

        # Load catalogs asynchronously via executor to avoid blocking the event loop
        # 1. Internal catalog
        internal_raw = await loop.run_in_executor(None, _load_json, settings.internal_catalog_path)
        if internal_raw:
            state.internal_raw_list = internal_raw
            state.internal_records = [
                state.normalizer.normalize_internal_product(item) for item in internal_raw
            ]
            state.internal_dict = {r.sku: r for r in state.internal_records}
            state.rule_engine.build_gtin_index(state.internal_records)
            state.feature_store.index_internal_catalog(state.internal_records)
            logger.info("Internal catalog loaded", tenant=tenant_id, count=len(state.internal_records))

        # 2. Competitor catalog
        competitor_raw = await loop.run_in_executor(None, _load_json, settings.competitor_catalog_path)
        if competitor_raw:
            state.competitor_raw_list = competitor_raw
            state.competitor_raw_dict = {item["competitor_sku"]: item for item in competitor_raw}
            logger.info("Competitor catalog loaded", tenant=tenant_id, count=len(state.competitor_raw_list))

        states[tenant_id] = state
    return states


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Configures login, then loads tenant data on startup; shuts down on exit."""
    app.state.authenticator = build_authenticator(settings)  # startup fails when login is not configured

    logger.info("Initialising Retail Competitor Intelligence Platform", mode=settings.execution_mode.value)
    app.state.tenants = await load_tenant_states()

    yield

    logger.info("Shutting down Retail Competitor Intelligence Platform.")


def create_app() -> FastAPI:
    """Application factory — enables clean testing and multi-worker deployments."""
    _app = FastAPI(
        title="Retail Competitor Intelligence — Autonomous Hybrid Platform",
        version="1.2.0",
        lifespan=lifespan,
    )

    # 1. Correlation ID middleware (add first so it wraps all handlers)
    _app.add_middleware(CorrelationIDMiddleware)

    # 2. CORS — explicit origin list (wildcard + credentials is spec-invalid)
    _app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.allowed_origins_list,
        allow_credentials=True,
        allow_methods=["GET", "POST", "PUT", "DELETE", "OPTIONS"],
        allow_headers=["*"],
    )

    # 3. API Routers. Authentication applies to each router, so a new route cannot be public by mistake.
    for router in (
        intelligence_router, catalog_router, metrics_router, drift_router, hitl_router,
        graph_router, pipelines_router, recommendations_router, chaos_router, governance_router,
    ):
        _app.include_router(router, dependencies=[Depends(authenticate)])

    # 4. Static files & Jinja2 templates
    frontend_dir = Path(__file__).resolve().parent.parent.parent / "frontend"
    if not frontend_dir.exists():
        frontend_dir = Path(__file__).resolve().parent.parent / "frontend"

    static_dir = frontend_dir / "static"
    templates_dir = frontend_dir / "templates"

    if static_dir.exists():
        _app.mount("/static", StaticFiles(directory=str(static_dir)), name="static")

    jinja_env = (
        Environment(loader=FileSystemLoader(str(templates_dir)))
        if templates_dir.exists()
        else None
    )

    @_app.get("/health", response_model=HealthResponse, response_model_exclude_none=True)
    async def health_check(request: Request):
        """Public liveness probe. It reports catalog sizes only in demo mode, because they are tenant data."""
        response = HealthResponse(
            status="HEALTHY",
            app_name=settings.app_name,
            execution_mode=settings.execution_mode.value,
            vector_dimension=settings.vector_dimension,
        )
        if isinstance(request.app.state.authenticator, DemoAuthenticator):
            state: ApplicationState = request.app.state.tenants[settings.tenant_id]
            response.internal_catalog_size = len(state.internal_records)
            response.competitor_catalog_size = len(state.competitor_raw_list)
        return response

    @_app.get("/", response_class=HTMLResponse)
    @_app.get("/dashboard", response_class=HTMLResponse)
    async def serve_dashboard(request: Request):
        """Serves the glassmorphic single-page frontend application."""
        if jinja_env:
            template = jinja_env.get_template("index.html")
            return HTMLResponse(template.render(
                app_name="AURORA | Retail Competitor Intelligence",
                execution_mode=settings.execution_mode.value,
            ))
        return HTMLResponse("<h1>Retail Competitor Intelligence Dashboard (Template loading...)</h1>")

    return _app


# Application instance — used by uvicorn and pytest TestClient
app = create_app()
