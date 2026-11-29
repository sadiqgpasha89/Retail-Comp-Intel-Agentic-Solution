"""FastAPI Application Entrypoint: lifespan management, catalog pre-loading, and route mounting."""

import asyncio
import json
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from fastapi import Depends, FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from jinja2 import Environment, FileSystemLoader
from pydantic import BaseModel

from retail_intel.core.config import settings
from retail_intel.core.logging import configure_logging, get_logger
from retail_intel.api.auth import DemoAuthenticator, authenticate, build_authenticator
from retail_intel.api.middleware import CorrelationIDMiddleware
from retail_intel.api.schemas import HealthResponse
from retail_intel.data_engineering.ingestion.ingestion_pipeline import IngestionPipeline
from retail_intel.data_engineering.normalization.normalization_pipeline import (
    NormalizationPipeline,
    NormalizedProductRecord,
)
from retail_intel.data_engineering.feature_store.feature_store import FeatureStore
from retail_intel.data_engineering.stream.stream_broker import StreamBroker
from retail_intel.datascience.tier1_rules.deterministic_engine import DeterministicRuleEngine
from retail_intel.datascience.tier2_ml.bi_encoder import BiEncoderCandidateRetriever
from retail_intel.datascience.tier2_ml.cross_encoder import CrossEncoderScorer
from retail_intel.datascience.tier2_ml.anomaly_detector import PricingAnomalyDetector
from retail_intel.agents.tools.tool_registry import ToolRegistry, ToolRejected
from retail_intel.agents.supervisor import SupervisorAgent
from retail_intel.hitl.review_queue import HITLReviewQueue, HITLTask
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
from retail_intel.api.routes.collection import router as collection_router
from decimal import Decimal
from retail_intel.domain.audit import AuditLog
from retail_intel.domain.economics import SkuEconomics, SkuEconomicsInput, unit_cost
from retail_intel.domain.listing_price import PriceQuote, QuoteRequest, quote_listing
from retail_intel.domain.listing_signals import ListingSignals, listing_signals
from retail_intel.domain.match_classes import MatchDecision, MatchEvidence
from retail_intel.domain.pricing import FxRates
from retail_intel.domain.recommendations import PolicyConfig, PolicyEngine, RecommendationWorkflow
from retail_intel.domain.sources import CompetitorSource, SourceRegistry
from retail_intel.domain.store import ObservationStore, is_ephemeral

configure_logging(settings.log_level)
logger = get_logger("api.main")


def _observation_db_path(tenant_id: str) -> str:
    """Each tenant has its own database. The default tenant keeps the configured path."""
    path = settings.observation_db_path
    if path == ":memory:" or tenant_id == settings.tenant_id:
        return path
    p = Path(path)
    return str(p.with_name(f"{p.stem}.{tenant_id}{p.suffix}"))


class CatalogSnapshot(BaseModel):
    version: str
    internal: List[Dict[str, Any]]
    competitor: List[Dict[str, Any]]
    build_graph: bool = False  # add catalog nodes to the seed knowledge graph


class CatalogVersion(BaseModel):
    version: str


def check_storage_settings() -> None:
    """A production deployment must not lose its records at a restart."""
    if settings.app_env.lower() == "production" and is_ephemeral(settings.observation_db_path):
        raise RuntimeError("APP_ENV=production needs OBSERVATION_DB_PATH set to a database file on durable storage")


class ApplicationState:
    """
    The service context of one tenant: catalogs, vector index, knowledge graph, review queue,
    metrics, observations, audit log, sources and recommendations. Nothing here is shared between
    tenants. Each FastAPI worker process owns its own instances in app.state.tenants.

    The database is shared by the processes: catalogs, observations, audit log, sources, review queue
    and recommendations. The vector index, GTIN index and graph are caches rebuilt from the catalog.
    Metrics, drift statistics and fault simulations stay in one process and end with it.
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
        self.normalizer = NormalizationPipeline(fx_provider=lambda: self.fx_rates())
        self.ingestion_pipeline = IngestionPipeline(tenant_id=tenant_id)
        self.feature_store = FeatureStore()
        self.stream_broker = StreamBroker()
        self.rule_engine = DeterministicRuleEngine()
        self.bi_encoder = BiEncoderCandidateRetriever(self.feature_store)
        self.cross_encoder = CrossEncoderScorer()
        self.anomaly_detector = PricingAnomalyDetector()
        self.tools = ToolRegistry()
        self.supervisor = SupervisorAgent(self.tools)
        self.metrics_engine = MetricsEngine()
        self.drift_radar = DriftRadar()

        # Governed domain layer: immutable observations, hash-chained audit, recommendation lifecycle.
        self.observations = ObservationStore(_observation_db_path(tenant_id))
        self.audit_log = AuditLog(sink=self.observations)  # append-only table, hash-chained
        self.source_registry = SourceRegistry(self.observations.documents("source", CompetitorSource))
        self.hitl_queue = HITLReviewQueue(
            self.observations.documents("hitl_task", HITLTask), self.observations.transaction
        )
        self.match_decisions = self.observations.documents("match_decision", MatchDecision)
        self._fx = self.observations.documents("fx_rates", FxRates)
        self._economics = self.observations.documents("sku_economics", SkuEconomics)
        self._catalogs = self.observations.documents("catalog", CatalogSnapshot)
        self._catalog_versions = self.observations.documents("catalog_version", CatalogVersion)
        self.catalog_version: Optional[str] = None  # version that the caches were built from
        self.catalog_has_graph = False
        self.workflow = RecommendationWorkflow(
            audit=self.audit_log,
            policy=PolicyEngine(
                PolicyConfig(
                    min_margin_pct=Decimal(str(settings.min_gross_margin_pct)),
                    max_change_pct=Decimal(str(settings.max_price_change_pct)),
                )
            ),
            store=self.observations,
            integration=None,  # no write integration is shipped (ADR-007)
            writes_enabled=settings.writes_enabled,
        )

    def fx_rates(self) -> Optional[FxRates]:
        """The rate table that an administrator supplied, or None. No rate is ever assumed."""
        return self._fx.get("current")

    def set_fx_rates(self, rates: FxRates, actor: str) -> None:
        with self.observations.transaction():
            uri, _ = self.observations.put_evidence(rates.model_dump_json())
            self._fx["current"] = rates
            self.audit_log.record(
                actor,
                "fx_rates_set",
                "fx_rates",
                "current",
                {"base": rates.base, "source": rates.source, "as_of": rates.as_of.isoformat(), "evidence": uri},
            )

    def quote(self, listing: Dict[str, Any], request: Optional[QuoteRequest] = None) -> PriceQuote:
        """The canonical price of a competitor catalog record."""
        return quote_listing(listing, fx=self.fx_rates(), request=request)

    def signals(self, listing_id: str) -> ListingSignals:
        item = self.competitor_raw_dict.get(listing_id) or {}
        return listing_signals(
            self.observations,
            tenant_id=self.tenant_id,
            listing_id=listing_id,
            competitor_id=item.get("competitor_id"),
            fx=self.fx_rates(),
        )

    def comparable_prices(self) -> List[float]:
        quotes = (self.quote(item) for item in self.competitor_raw_list)
        return [float(q.effective_price) for q in quotes if q.effective_price is not None]

    def economics(self, sku: str) -> Optional[SkuEconomics]:
        return self._economics.get(sku)

    def set_economics(self, sku: str, given: SkuEconomicsInput, actor: str) -> SkuEconomics:
        with self.observations.transaction():
            uri, _ = self.observations.put_evidence({"internal_sku": sku, **given.model_dump(mode="json")})
            record = SkuEconomics(
                **given.model_dump(),
                internal_sku=sku,
                recorded_by=actor,
                recorded_at=datetime.now(timezone.utc),
                evidence_ref=uri,
            )
            self._economics[sku] = record
            self.audit_log.record(
                actor,
                "sku_economics_set",
                "sku_economics",
                sku,
                {"source": record.source, "period_end": record.period_end.isoformat(), "evidence": uri},
            )
        return record

    def unit_cost(self, raw: Dict[str, Any]) -> Optional[float]:
        """The unit cost of an internal product, or None. The approval policy uses the same rule."""
        cost = unit_cost(raw, self.economics(raw.get("sku", "")), settings.economics_max_age_days).unit_cost
        return None if cost is None else float(cost)

    def record_match_decision(self, decision: MatchDecision, listings: Dict[str, Dict[str, Any]]) -> None:
        """Stores a decision with the source records that it used, and audits it, in one transaction."""
        with self.observations.transaction():
            for kind, payload in listings.items():
                uri, _ = self.observations.put_evidence(payload)
                decision.evidence.append(MatchEvidence(kind=kind, detail="Source record", reference=uri))
            self.match_decisions[decision.decision_id] = decision
            self.audit_log.record(
                "pipeline",
                "match_decision",
                "match_decision",
                decision.decision_id,
                {
                    "listing": decision.competitor_listing_id,
                    "class": decision.match_class.value,
                },
            )

    def publish_catalog(
        self, internal: List[Dict[str, Any]], competitor: List[Dict[str, Any]], build_graph: bool = False
    ) -> int:
        """Makes a new catalog current for all processes. Returns the number of indexed internal products."""
        snapshot = CatalogSnapshot(
            version=uuid.uuid4().hex, internal=internal, competitor=competitor, build_graph=build_graph
        )
        self._apply_catalog(snapshot)  # first, so that a catalog that cannot be indexed is never stored
        with self.observations.transaction():
            self._catalogs["current"] = snapshot
            self._catalog_versions["current"] = CatalogVersion(version=snapshot.version)
        return len(self.internal_records)

    def refresh_catalog(self) -> None:
        """Rebuilds the caches when another process published a newer catalog."""
        stored = self._catalog_versions.get("current")
        if stored and stored.version != self.catalog_version:
            self._apply_catalog(self._catalogs["current"])

    def _apply_catalog(self, snapshot: CatalogSnapshot) -> None:
        self.catalog_version = None  # a failure below leaves the caches marked as stale
        records = [self.normalizer.normalize_internal_product(item) for item in snapshot.internal]
        competitor = {item["competitor_sku"]: item for item in snapshot.competitor}
        self.internal_raw_list, self.internal_records = snapshot.internal, records
        self.internal_dict = {r.sku: r for r in records}
        self.competitor_raw_list, self.competitor_raw_dict = snapshot.competitor, competitor
        self.rule_engine.build_gtin_index(records)
        if records:
            self.feature_store.index_internal_catalog(records)
        self.tools.knowledge_graph.clear()
        if snapshot.build_graph:
            self._add_catalog_to_graph(snapshot)
        self.catalog_has_graph = snapshot.build_graph
        self.catalog_version = snapshot.version

    def _add_catalog_to_graph(self, snapshot: CatalogSnapshot) -> None:
        graph = self.tools.knowledge_graph
        for item in snapshot.internal:
            graph.add_node(
                item["sku"],
                "Internal_SKU",
                {
                    "title": item["title"],
                    "msrp": item["current_price"],
                    "brand": item["brand"],
                    "category": item.get("canonical_category", "General"),
                },
            )
            specs = item.get("specifications", {})
            if oem_id := specs.get("oem_factory_id"):
                graph.add_node(
                    oem_id,
                    "OEM_Factory",
                    {
                        "name": specs.get("oem_factory_name", oem_id),
                        "region": specs.get("oem_region", "Global"),
                    },
                )
                graph.add_edge(item["sku"], oem_id, "MANUFACTURED_BY", {})
        for item in snapshot.competitor:
            price = self.quote(item).effective_price
            graph.add_node(
                item["competitor_sku"],
                "Competitor_SKU",
                {
                    "title": item["title"],
                    "effective_price": None if price is None else float(price),
                    "competitor": item["competitor_name"],
                },
            )
            if oem_id := item.get("specifications", {}).get("oem_factory_id"):
                graph.add_edge(item["competitor_sku"], oem_id, "MANUFACTURED_BY", {})


async def load_tenant_states() -> Dict[str, ApplicationState]:
    """Builds one isolated service context per tenant. A stored catalog wins; a new database gets the demo catalog."""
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
        internal_raw = await loop.run_in_executor(None, _load_json, settings.internal_catalog_path)
        competitor_raw = await loop.run_in_executor(None, _load_json, settings.competitor_catalog_path)
        with state.observations.transaction():  # one process seeds a new database
            if "current" in state._catalog_versions:
                state.refresh_catalog()
            else:
                state.publish_catalog(internal_raw, competitor_raw)
        logger.info(
            "Catalog loaded",
            tenant=tenant_id,
            internal=len(state.internal_records),
            competitor=len(state.competitor_raw_list),
        )

        states[tenant_id] = state
    return states


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Configures login, then loads tenant data on startup; shuts down on exit."""
    app.state.authenticator = build_authenticator(settings)  # startup fails when login is not configured
    check_storage_settings()

    logger.info("Initialising Retail Competitor Intelligence Platform", mode=settings.execution_mode.value)
    app.state.tenants = await load_tenant_states()

    yield

    logger.info("Shutting down Retail Competitor Intelligence Platform.")


async def refresh_tenant_catalog(request: Request) -> None:
    """Runs after authentication, on the event loop, so that no handler runs while the caches change."""
    request.state.app_state.refresh_catalog()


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
        intelligence_router,
        catalog_router,
        metrics_router,
        drift_router,
        hitl_router,
        graph_router,
        pipelines_router,
        recommendations_router,
        chaos_router,
        governance_router,
        collection_router,
    ):
        _app.include_router(router, dependencies=[Depends(authenticate), Depends(refresh_tenant_catalog)])

    @_app.exception_handler(ToolRejected)
    async def tool_rejected(request: Request, exc: ToolRejected):
        """Listing values that no tool accepts (for example a negative price) are an input error."""
        return JSONResponse(status_code=422, content={"detail": str(exc)})

    # 4. Static files & Jinja2 templates
    frontend_dir = Path(__file__).resolve().parent.parent.parent / "frontend"
    if not frontend_dir.exists():
        frontend_dir = Path(__file__).resolve().parent.parent / "frontend"

    static_dir = frontend_dir / "static"
    templates_dir = frontend_dir / "templates"

    if static_dir.exists():
        _app.mount("/static", StaticFiles(directory=str(static_dir)), name="static")

    jinja_env = Environment(loader=FileSystemLoader(str(templates_dir))) if templates_dir.exists() else None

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
            return HTMLResponse(
                template.render(
                    app_name="AURORA | Retail Competitor Intelligence",
                    execution_mode=settings.execution_mode.value,
                )
            )
        return HTMLResponse("<h1>Retail Competitor Intelligence Dashboard (Template loading...)</h1>")

    return _app


# Application instance — used by uvicorn and pytest TestClient
app = create_app()
