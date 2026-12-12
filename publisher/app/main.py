from __future__ import annotations

from datetime import datetime, timezone

from fastapi import FastAPI, Header, HTTPException

from audit.models import AuditLogRecord
from audit.repository import SQLiteAuditRepository
from policy.engine import PolicyEngine
from policy.models import ConsentVC
from policy.store import ConsentStore
from publisher.app.config import Settings
from publisher.app.logging_utils import configure_logging
from publisher.app.models import SimulatePublishRequest
from publisher.app.mqtt_subscriber import MQTTSubscriber
from publisher.app.pipeline import MessageProcessor
from publisher.app.platform_client import PlatformClient
from publisher.app.c2pa_provenance import C2paProvenance
from publisher.app.chain_client import ProvenanceTokenClient
from publisher.app.image_redactor import ImageRedactor
from publisher.app.media_routes import build_router as build_media_router
from publisher.app.viewer_routes import build_router as build_viewer_router
from publisher.app.provider_routes import build_router as build_provider_router
from publisher.app.semantic_analyzer import SemanticAnalyzer
from publisher.app.semantic_routes import build_router as build_semantic_router
from publisher.app.trust_aware_renderer import TrustAwareRenderer
from publisher.app.trust_policy import TrustPolicyEngine
from publisher.app.vlm_client import VLMClient
from publisher.app.ssi import issuer_routes, verifier_routes
from publisher.app.ssi.config import SSISettings
from publisher.app.ssi.keys import IssuerKeyStore
from publisher.app.ssi.pex_client import PEXSidecarClient
from publisher.app.ssi.presentation_defs import PresentationDefinitionStore
from publisher.app.ssi.state import SSIStateStore


configure_logging()
settings = Settings()
ssi_settings = SSISettings()

consent_store = ConsentStore(settings.consent_store_path)
audit_repo = SQLiteAuditRepository(settings.audit_db_path)
policy_engine = PolicyEngine()
platform_client = PlatformClient(settings.platform_api_url)

# Stage T (VLM extension): both injectors are None when their backend
# settings are empty -- the pipeline then runs the legacy 3-tier path
# unchanged. With `--profile vlm` (compose) the env vars get set and
# the corresponding clients spin up.
vlm_client = VLMClient.from_settings(settings)
# Stage P (C2PA provenance): None unless C2PA_ENABLED. P1 verifies
# uploads in /media/upload; P2 signs the Tier 2 blur (redactor) and
# mints a ProvenanceToken per event (pipeline) when configured.
c2pa_provenance = C2paProvenance.from_settings(settings)
provenance_token = ProvenanceTokenClient.from_settings(settings)
image_redactor = ImageRedactor.from_settings(settings, provenance=c2pa_provenance)

processor = MessageProcessor(
    publisher_id=settings.publisher_id,
    default_purpose=settings.default_purpose,
    consent_store=consent_store,
    policy_engine=policy_engine,
    audit_repo=audit_repo,
    platform_client=platform_client,
    vlm_client=vlm_client,
    image_redactor=image_redactor,
    media_store_path=settings.media_store_path if c2pa_provenance else None,
    provenance_token=provenance_token,
    c2pa_provenance=c2pa_provenance,
)

mqtt_subscriber = MQTTSubscriber(
    host=settings.mqtt_broker_host,
    port=settings.mqtt_broker_port,
    topics=settings.topic_list,
    processor=processor,
)

app = FastAPI(title="IW3IP Data Publisher", version="0.1.0")
app.state.ingested = []

# The marketplace UI (iot-market-ui, :5173) calls /marketplace/claim,
# /marketplace/register and /platform/data from the browser, so the
# publisher must answer CORS preflights. Comma-separated origins; "*"
# (default) suits the local hands-on.
if settings.cors_allow_origin_list:
    from fastapi.middleware.cors import CORSMiddleware

    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_allow_origin_list,
        allow_methods=["*"],
        allow_headers=["*"],
    )

import logging
from starlette.requests import Request as _StarletteRequest
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

_ssi_error_log = logging.getLogger("ssi.error")


@app.exception_handler(HTTPException)
async def _log_http_exception(request: _StarletteRequest, exc: HTTPException):
    if exc.status_code >= 400:
        _ssi_error_log.error("HTTP %s on %s %s: %s", exc.status_code, request.method, request.url.path, exc.detail)
    return JSONResponse(status_code=exc.status_code, content={"detail": exc.detail})


@app.exception_handler(RequestValidationError)
async def _log_validation_exception(request: _StarletteRequest, exc: RequestValidationError):
    _ssi_error_log.error("422 on %s %s: %s", request.method, request.url.path, exc.errors())
    return JSONResponse(status_code=422, content={"detail": exc.errors()})

ssi_keys = IssuerKeyStore(ssi_settings.issuer_key_path)
ssi_state = SSIStateStore(
    offer_ttl=ssi_settings.offer_ttl_seconds,
    response_ttl=ssi_settings.response_ttl_seconds,
)
ssi_definitions = PresentationDefinitionStore(ssi_settings.presentation_defs_dir)
ssi_pex_client = PEXSidecarClient(ssi_settings.pex_sidecar_url)

app.include_router(
    issuer_routes.build_router(
        issuer_routes.IssuerDeps(
            settings=ssi_settings, keys=ssi_keys, state=ssi_state,
            audit_repo=audit_repo,
        )
    )
)
app.include_router(
    verifier_routes.build_router(
        verifier_routes.VerifierDeps(
            settings=ssi_settings,
            keys=ssi_keys,
            state=ssi_state,
            definitions=ssi_definitions,
            audit_repo=audit_repo,
            pex_client=ssi_pex_client,
        )
    )
)
# Stage T (case B): media gateway. POST /media/upload writes the blob,
# GET /media/<sha>.<ext> serves it. Tier-aware projection in
# /platform/data already filters image_url / video_url per tier.
app.include_router(
    build_media_router(
        store_path=settings.media_store_path,
        public_base_url=settings.media_public_base_url,
        ipfs_api_url=settings.ipfs_api_url,
        ipfs_gateway_url=settings.ipfs_gateway_url,
        provenance=c2pa_provenance,
        audit_repo=audit_repo,
    )
)

# Stage T (PWA viewer): /viewer + /buyer/start render the buyer-side
# UX so neither phone nor PC needs to copy URLs by hand. Both pages
# are plain HTML + small JS so they work uniformly on Safari, Chrome,
# Edge, Firefox.
app.include_router(build_viewer_router())

# Stage T (PWA provider): /provider/start (c1) + /provider (c2) +
# /provider/publish (c2). The first two are HTML pages; the third is
# a Bearer-SellerToken-gated wrapper around processor.process_message
# whose dataset (resolved from the topic) must be in the SellerToken's
# licensed_datasets.
app.include_router(
    build_provider_router(
        ssi_state=ssi_state,
        processor=processor,
        audit_repo=audit_repo,
    )
)

# Stage T+ (semantic-tier pipeline): /semantic/analyze + /semantic/render.
# These wrap the SemanticAnalyzer / TrustPolicyEngine / TrustAwareRenderer
# so the /provider page (or any future iPhone-side client) can run the
# fail-closed disclosure flow without re-implementing it. Production
# viewer paths (/viewer + /platform/data) call into the renderer
# directly with the ViewerToken context; /semantic/* is the dev /
# integration affordance.
_semantic_analyzer = SemanticAnalyzer.from_settings(settings)
_trust_policy_engine = TrustPolicyEngine(
    allow_unknown_at_high=settings.semantic_allow_unknown_at_high,
)
_trust_aware_renderer = TrustAwareRenderer()
app.include_router(
    build_semantic_router(
        analyzer=_semantic_analyzer,
        policy_engine=_trust_policy_engine,
        renderer=_trust_aware_renderer,
        ssi_state=ssi_state,
        media_store_path=settings.media_store_path,
        audit_repo=audit_repo,
    )
)


@app.on_event("startup")
def on_startup() -> None:
    mqtt_subscriber.start()


@app.on_event("shutdown")
def on_shutdown() -> None:
    mqtt_subscriber.stop()


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok", "service": "publisher"}


@app.get("/consents")
def list_consents() -> list[dict]:
    return [c.model_dump(mode="json") for c in consent_store.list()]


@app.post("/consents")
def create_or_update_consent(consent: ConsentVC) -> dict:
    stored = consent_store.upsert(consent)
    return {"status": "stored", "consent": stored.model_dump(mode="json")}


@app.delete("/consents/{vc_id}")
def delete_consent(vc_id: str) -> dict:
    deleted = consent_store.delete(vc_id)
    if not deleted:
        raise HTTPException(status_code=404, detail="Consent not found")
    return {"status": "deleted", "vc_id": vc_id}


@app.post("/simulate/publish")
def simulate_publish(req: SimulatePublishRequest) -> dict:
    return processor.process_message(req.topic, req.payload, req.purpose)


@app.get("/audit/logs")
def list_audit_logs(limit: int = 100) -> list[dict]:
    return audit_repo.list_recent(limit)


@app.post("/platform/ingest")
def platform_ingest(
    body: dict,
    authorization: str | None = Header(default=None),
) -> dict:
    # Bearer header is the wallet/PolicyToken path. No header = legacy
    # Phase 2 consent_store path (see /consents JSON), kept for the existing
    # webcam-event-sharing / environment-disaster hands-on flows.
    if authorization:
        scheme, _, token = authorization.partition(" ")
        if scheme.lower() != "bearer" or not token:
            raise HTTPException(status_code=401, detail="invalid_authorization_header")
        dataset_id = body.get("dataset_id")
        if not dataset_id:
            raise HTTPException(status_code=400, detail="dataset_id_required")
        # Try PolicyToken first (single-use, Stage 1).
        # Fall through to ServiceToken (multi-use, M2M) if not recognized.
        pt, p_reason = ssi_state.consume_policy_token(token, dataset_id=dataset_id)
        st = None
        s_reason = None
        if not pt and p_reason == "unknown":
            st, s_reason = ssi_state.use_service_token(token, dataset_id=dataset_id)
        if not pt and not st:
            # Prefer the more informative error: if ServiceToken matched but
            # had a non-trivial issue (expired/dataset_mismatch), surface that;
            # otherwise default to the PolicyToken error space (which Stage 1
            # users expect and which is also right for "really unknown token").
            if s_reason and s_reason != "unknown":
                reason = s_reason
                kind = "service"
            else:
                reason = p_reason
                kind = "policy"
            audit_repo.write(
                AuditLogRecord(
                    ts=datetime.now(timezone.utc).isoformat(),
                    action="deny",
                    subject_did="unknown",
                    dataset_id=str(dataset_id),
                    purpose=str(body.get("purpose") or "unknown"),
                    reason=f"{kind}_token_{reason}",
                    message_hash="",
                    raw_topic="platform/ingest",
                    holder_did=None,
                    vc_hash=None,
                    presentation_verified="deny",
                )
            )
            status = 401 if reason in ("unknown", "expired") else 403
            raise HTTPException(status_code=status, detail=f"{kind}_token_{reason}")
        if pt:
            audit_repo.write(
                AuditLogRecord(
                    ts=datetime.now(timezone.utc).isoformat(),
                    action="allow",
                    subject_did=pt.holder_did or "unknown",
                    dataset_id=pt.dataset_id,
                    purpose=pt.purpose,
                    reason=f"policy_token_consumed:{pt.jti}",
                    message_hash="",
                    raw_topic="platform/ingest",
                    holder_did=pt.holder_did,
                    vc_hash=None,
                    presentation_verified="allow",
                )
            )
        else:
            audit_repo.write(
                AuditLogRecord(
                    ts=datetime.now(timezone.utc).isoformat(),
                    action="allow",
                    subject_did=st.holder_did or "unknown",
                    dataset_id=st.dataset_id,
                    purpose=str(body.get("purpose") or "write_continuous"),
                    reason=f"service_token_used:{st.jti}:{st.write_count}",
                    message_hash="",
                    raw_topic="platform/ingest",
                    holder_did=st.holder_did,
                    vc_hash=None,
                    presentation_verified="allow",
                )
            )
    app.state.ingested.append(body)
    return {"status": "received", "count": len(app.state.ingested)}


@app.get("/platform/ingest")
def platform_ingest_list() -> list[dict]:
    # Unauthenticated dump of everything ingested. Demo-only: disabled
    # unless PLATFORM_INGEST_READ_ENABLED=true, because it bypasses the
    # ViewerToken gate on /platform/data.
    if not settings.platform_ingest_read_enabled:
        raise HTTPException(status_code=404, detail="platform_ingest_read_disabled")
    return app.state.ingested


@app.get("/platform/data")
def platform_data(
    dataset_id: str | None = None,
    merchandise: str | None = None,
    authorization: str | None = Header(default=None),
) -> dict:
    """Read ingested rows for a dataset, gated by ViewerToken.

    Two ways to identify the dataset:
      - dataset_id=<id>            (Stage 3 / generic)
      - merchandise=<address>      (Stage 5 / v2: resolves the
                                    dataset_id via the marketplace claim
                                    indexed during /marketplace/claim)
    Exactly one of the two is required.
    """
    if not authorization:
        raise HTTPException(status_code=401, detail="missing_authorization_header")
    scheme, _, token = authorization.partition(" ")
    if scheme.lower() != "bearer" or not token:
        raise HTTPException(status_code=401, detail="invalid_authorization_header")

    if (dataset_id is None) == (merchandise is None):
        raise HTTPException(
            status_code=400,
            detail="provide_exactly_one_of_dataset_id_or_merchandise",
        )

    if merchandise is not None:
        resolved = ssi_state.dataset_for_merchandise(merchandise)
        if resolved is None:
            raise HTTPException(
                status_code=404,
                detail=f"unknown_merchandise:{merchandise}",
            )
        dataset_id = resolved

    vt, reason = ssi_state.use_viewer_token(token, dataset_id=dataset_id)
    if not vt:
        audit_repo.write(
            AuditLogRecord(
                ts=datetime.now(timezone.utc).isoformat(),
                action="deny",
                subject_did="unknown",
                dataset_id=dataset_id,
                purpose="read",
                reason=f"viewer_token_{reason}",
                message_hash="",
                raw_topic="platform/data",
                holder_did=None,
                vc_hash=None,
                presentation_verified="deny",
            )
        )
        status = 401 if reason in ("unknown", "expired") else 403
        raise HTTPException(status_code=status, detail=f"viewer_token_{reason}")
    rows = [r for r in app.state.ingested if r.get("dataset_id") == dataset_id]

    # Stage T (case alpha): project each row according to the
    # ViewerToken's allowed_views. Tier 1 (event) hides image_cid /
    # video_cid; Tier 2 (image) reveals image_cid; Tier 3 (video)
    # reveals both. This is a strict allowlist: unknown view keys
    # never leak.
    allowed_views = vt.allowed_views or ["event"]

    # Stage T (case B): media URLs (image_url / video_url) are filtered
    # alongside the legacy CID keys. The two coexist so the same row can
    # carry both an IPFS CID (Stage T case C) and a publisher-hosted
    # URL during migration.
    _IMAGE_KEYS = ("image_cid", "image_url")
    _VIDEO_KEYS = ("video_cid", "video_url", "video_duration_sec")
    # Stage T (VLM extension): image_redacted / description_full /
    # description_summary are projected alongside the legacy keys.
    # processing_warnings always passes through so receivers can see
    # which derivatives were degraded.
    _IMAGE_REDACTED_KEYS = ("image_url_redacted", "image_cid_redacted")
    _DESCRIPTION_FULL_KEYS = ("description_full",)
    _DESCRIPTION_SUMMARY_KEYS = ("description_summary",)
    _AUDIT_KEYS = ("description_model", "description_generated_at")

    # Stage P (spec §7.2): the provenance object is filtered per field.
    # Every tier sees the manifest label, validation state and token;
    # the summary hash and the signed summary card (P3) only receivers of
    # the summary (a short summary could otherwise be confirmed by
    # guessing, and the card shows the text); the signer name only
    # Tier 2+ (image or image_redacted); the Tier 2 derivative's manifest
    # only receivers of image_redacted.
    _PROVENANCE_ALL = (
        "manifest_label", "validation_state",
        "token_id", "token_contract", "anchor_tx", "token_reused",
    )

    def _project_provenance(p: dict) -> dict:
        out = {k: p[k] for k in _PROVENANCE_ALL if k in p}
        if "description_summary" in allowed_views:
            for k in ("derived_sha256", "summary_card_url", "summary_manifest_label"):
                if k in p:
                    out[k] = p[k]
        if "signer" in p and ({"image", "image_redacted"} & set(allowed_views)):
            out["signer"] = p["signer"]
        if "redacted_manifest_label" in p and "image_redacted" in allowed_views:
            out["redacted_manifest_label"] = p["redacted_manifest_label"]
        return out

    def _project(row: dict) -> dict:
        out: dict = {}
        for k, v in row.items():
            if k == "provenance" and isinstance(v, dict):
                out[k] = _project_provenance(v)
                continue
            if k in _IMAGE_KEYS and "image" not in allowed_views:
                continue
            if k in _VIDEO_KEYS and "video" not in allowed_views:
                continue
            if k in _IMAGE_REDACTED_KEYS and "image_redacted" not in allowed_views:
                continue
            if k in _DESCRIPTION_FULL_KEYS and "description_full" not in allowed_views:
                continue
            if k in _DESCRIPTION_SUMMARY_KEYS and "description_summary" not in allowed_views:
                continue
            # _AUDIT_KEYS / processing_warnings: always pass through
            # so the receiver knows which model produced the
            # description_summary they're allowed to see.
            out[k] = v
        return out

    rows = [_project(r) for r in rows]

    audit_repo.write(
        AuditLogRecord(
            ts=datetime.now(timezone.utc).isoformat(),
            action="allow",
            subject_did=vt.holder_did or "unknown",
            dataset_id=vt.dataset_id,
            purpose="read",
            reason=(
                f"viewer_token_used:{vt.jti}:{vt.read_count}"
                f":views={'+'.join(allowed_views) if allowed_views else 'none'}"
            ),
            message_hash="",
            raw_topic="platform/data",
            holder_did=vt.holder_did,
            vc_hash=None,
            presentation_verified="allow",
        )
    )
    # Stage 7: surface the registered seller_did when the data is being
    # read via a merchandise lookup so buyers see who sold it. For
    # plain dataset_id reads we leave seller_did out (no merchandise
    # context available).
    seller_did = (
        ssi_state.seller_for_merchandise(merchandise) if merchandise else None
    )
    return {
        "dataset_id": vt.dataset_id,
        "count": len(rows),
        "read_count": vt.read_count,
        "seller_did": seller_did or ("unknown" if merchandise else None),
        "allowed_views": allowed_views,
        "rows": rows,
    }


# ---- Marketplace VC Bridge (v2 / M2) ----
# The bridge service POSTs here when a Merchandise.Purchase event fires.
# We record the (eth_addr, tx_hash, merchandise) context and return an
# OID4VCI offer URL bound to that context. The actual PurchaseViewerVC
# type (with merchandise/tx claims) lands in M3; for M2 we return an
# offer that issues a regular ViewerVC scoped to the dataset.

import json as _json
import urllib.parse as _urllib
from publisher.app.ssi.url_utils import externally_reachable_base_url
from starlette.requests import Request as _Request


@app.post("/marketplace/claim")
def marketplace_claim(body: dict, request: _Request) -> dict:
    required_fields = (
        "merchandise_address",
        "buyer_eth_addr",
        "tx_hash",
        "dataset_id",
    )
    for f in required_fields:
        if not body.get(f):
            raise HTTPException(status_code=400, detail=f"missing_field:{f}")

    # Stage T (case alpha): if the bridge / iot-market-ui includes the
    # buyer's DataUserVC trust attributes in the claim body, evaluate
    # the trust score now and bake the resulting allowed_views into the
    # claim. Without these, allowed_views defaults to ["event"] (Tier 1).
    allowed_views: list[str] | None = None
    trust_score: int | None = None
    access_level: str | None = None
    data_user_attrs = body.get("data_user_attrs")
    if isinstance(data_user_attrs, dict) and data_user_attrs:
        from publisher.app.ssi.trust_score import evaluate_from_claims
        # Stage T (VLM extension): when --profile vlm is on the
        # marketplace claim mints a 4-tier allowed_views (full / access
        # / summary / denied) that the /platform/data projector then
        # uses. Off, the legacy 3-tier mapping is unchanged so existing
        # tests keep their assertions valid.
        evaluation = evaluate_from_claims(
            data_user_attrs, vlm_profile=settings.vlm_enabled
        )
        allowed_views = list(evaluation.allowed_views)
        trust_score = evaluation.trust_score
        access_level = evaluation.access_level

    claim, created = ssi_state.create_marketplace_claim(
        merchandise_address=body["merchandise_address"],
        buyer_eth_addr=body["buyer_eth_addr"],
        tx_hash=body["tx_hash"],
        dataset_id=body["dataset_id"],
        purchase_amount_wei=str(body.get("purchase_amount_wei", "0")),
        allowed_views=allowed_views,
        trust_score=trust_score,
        access_level=access_level,
    )

    # Stitch the claim's pre_authorized_code into a credential offer that
    # the publisher's existing /issuer/* path knows how to redeem. M3 will
    # extend offer creation to fold merchandise context into the issued
    # PurchaseViewerVC; for now we register the claim's code as a regular
    # ViewerVC offer for the dataset.
    if created:
        # Reserve an Offer entry so /issuer/token can find the
        # pre_authorized_code we just minted. M3: PurchaseViewerVC
        # binds merchandise + tx + buyer_eth_addr to the issued credential.
        # Stage T (case alpha) — pick a tier-aware credential_configuration_id
        # so the wallet renders three distinct cards (Full / Image / Event-only).
        from publisher.app.ssi.issuer_routes import (
            purchase_viewer_config_id_for_access_level,
        )
        tier_cfg_id = purchase_viewer_config_id_for_access_level(
            claim.access_level
        )
        ssi_state._offers[claim.pre_authorized_code] = (  # noqa: SLF001
            __import__("publisher.app.ssi.state", fromlist=["Offer"]).Offer(
                pre_authorized_code=claim.pre_authorized_code,
                credential_config_id=tier_cfg_id,
                dataset_id=claim.dataset_id,
                purpose="read",
                allowed_purposes=["read"],
                created_at=claim.created_at,
                vc_kind="PurchaseViewerVC",
            )
        )
        audit_repo.write(
            AuditLogRecord(
                ts=datetime.now(timezone.utc).isoformat(),
                action="allow",
                subject_did=f"eth:{claim.buyer_eth_addr}",
                dataset_id=claim.dataset_id,
                purpose="purchase",
                reason=f"claim_received:{claim.claim_id}:tx={claim.tx_hash}",
                message_hash="",
                raw_topic="marketplace/claim",
                holder_did=None,  # M3 fills this in once wallet completes
                vc_hash=None,
                presentation_verified="allow",
            )
        )

    public_base = externally_reachable_base_url(request, ssi_settings.issuer_base_url)
    # Stage T (case alpha) — point the deeplink at the tier-aware config id
    # so the wallet labels the resulting card as Full / Image / Event-only.
    if created:
        deeplink_cfg_id = tier_cfg_id  # noqa: F821 — defined in `if created` above
    else:
        from publisher.app.ssi.issuer_routes import (
            purchase_viewer_config_id_for_access_level as _resolve_cfg,
        )
        deeplink_cfg_id = _resolve_cfg(claim.access_level)
    co = {
        "credential_issuer": public_base,
        "credential_configuration_ids": [deeplink_cfg_id],
        "grants": {
            "urn:ietf:params:oauth:grant-type:pre-authorized_code": {
                "pre-authorized_code": claim.pre_authorized_code,
            }
        },
    }
    deeplink = (
        "openid-credential-offer://?credential_offer="
        + _urllib.quote(_json.dumps(co, separators=(",", ":")))
    )
    offer_url = (
        f"{public_base}/issuer/offer?type=PurchaseViewerVC"
        f"&dataset_id={_urllib.quote(claim.dataset_id)}&purpose=read"
        f"&claim_id={claim.claim_id}"
    )
    return {
        "claim_id": claim.claim_id,
        "offer_url": offer_url,
        "deeplink": deeplink,
        "merchandise_address": claim.merchandise_address,
        "buyer_eth_addr": claim.buyer_eth_addr,
        "tx_hash": claim.tx_hash,
        "created": created,
    }


@app.get("/marketplace/claim/{claim_id}")
def marketplace_claim_status(claim_id: str) -> dict:
    c = ssi_state.get_marketplace_claim(claim_id)
    if not c:
        raise HTTPException(status_code=404, detail="claim_not_found")
    return {
        "claim_id": c.claim_id,
        "merchandise_address": c.merchandise_address,
        "buyer_eth_addr": c.buyer_eth_addr,
        "tx_hash": c.tx_hash,
        "dataset_id": c.dataset_id,
        "status": "delivered" if c.holder_did else "pending",
        "holder_did": c.holder_did,
    }


# ---- Marketplace seller registration (Stage 7 / C3) ----

from publisher.app.chain_client import ChainClient, ChainClientSettings  # noqa: E402

_chain_client = ChainClient(
    ChainClientSettings(rpc_url=settings.marketplace_hardhat_rpc)
)


@app.post("/marketplace/register")
def marketplace_register(
    body: dict,
    authorization: str | None = Header(default=None),
) -> dict:
    """Seller -> publisher: bind a Merchandise to a SellerVC holder.

    Required body fields: merchandise_address, seller_eth_addr,
    tx_hash, dataset_id. Authorization is a Bearer SellerToken.
    The dataset_id must be in the SellerToken's licensed_datasets;
    when MARKETPLACE_HARDHAT_RPC is configured we additionally verify
    Merchandise.getOwner() == seller_eth_addr (Stage 7 spec Q2).
    """
    if not authorization:
        raise HTTPException(status_code=401, detail="missing_authorization_header")
    scheme, _, token = authorization.partition(" ")
    if scheme.lower() != "bearer" or not token:
        raise HTTPException(status_code=401, detail="invalid_authorization_header")

    for f in ("merchandise_address", "seller_eth_addr", "tx_hash", "dataset_id"):
        if not body.get(f):
            raise HTTPException(status_code=400, detail=f"missing_field:{f}")

    merchandise_address = str(body["merchandise_address"])
    seller_eth_addr = str(body["seller_eth_addr"]).lower()
    tx_hash = str(body["tx_hash"])
    dataset_id = str(body["dataset_id"])

    seller_token, reason = ssi_state.use_seller_token(token, dataset_id=dataset_id)
    if not seller_token:
        audit_repo.write(
            AuditLogRecord(
                ts=datetime.now(timezone.utc).isoformat(),
                action="deny",
                subject_did=f"eth:{seller_eth_addr}",
                dataset_id=dataset_id,
                purpose="register",
                reason=f"seller_token_{reason}",
                message_hash="",
                raw_topic="marketplace/seller_registered",
                holder_did=None,
                vc_hash=None,
                presentation_verified="deny",
            )
        )
        status = 401 if reason in ("unknown", "expired") else 403
        raise HTTPException(status_code=status, detail=f"seller_token_{reason}")

    # On-chain owner verify (Stage 7 spec Q2). When the RPC is not
    # configured we skip the check and surface that fact in the audit
    # reason so it's visible after the fact.
    owner_verify = "skipped"
    if _chain_client._settings.enabled:  # noqa: SLF001
        on_chain_owner = _chain_client.merchandise_owner(merchandise_address)
        if on_chain_owner is None:
            owner_verify = "rpc_failed"
            audit_repo.write(
                AuditLogRecord(
                    ts=datetime.now(timezone.utc).isoformat(),
                    action="deny",
                    subject_did=seller_token.seller_did or f"eth:{seller_eth_addr}",
                    dataset_id=dataset_id,
                    purpose="register",
                    reason=f"chain_rpc_failed:{merchandise_address}",
                    message_hash="",
                    raw_topic="marketplace/seller_registered",
                    holder_did=seller_token.seller_did,
                    vc_hash=None,
                    presentation_verified="deny",
                )
            )
            raise HTTPException(status_code=502, detail="chain_rpc_failed")
        if on_chain_owner != seller_eth_addr:
            owner_verify = "mismatch"
            audit_repo.write(
                AuditLogRecord(
                    ts=datetime.now(timezone.utc).isoformat(),
                    action="deny",
                    subject_did=seller_token.seller_did or f"eth:{seller_eth_addr}",
                    dataset_id=dataset_id,
                    purpose="register",
                    reason=(
                        f"owner_mismatch:on_chain={on_chain_owner}:"
                        f"posted={seller_eth_addr}"
                    ),
                    message_hash="",
                    raw_topic="marketplace/seller_registered",
                    holder_did=seller_token.seller_did,
                    vc_hash=None,
                    presentation_verified="deny",
                )
            )
            raise HTTPException(status_code=403, detail="owner_mismatch")
        owner_verify = "verified"

    seller_did = seller_token.seller_did or "unknown"
    ssi_state.bind_merchandise_seller(merchandise_address, seller_did)

    audit_repo.write(
        AuditLogRecord(
            ts=datetime.now(timezone.utc).isoformat(),
            action="allow",
            subject_did=seller_did,
            dataset_id=dataset_id,
            purpose="register",
            reason=(
                f"seller_register:jti={seller_token.jti}:"
                f"merchandise={merchandise_address}:eth={seller_eth_addr}:"
                f"tx={tx_hash}:owner_verify={owner_verify}"
            ),
            message_hash="",
            raw_topic="marketplace/seller_registered",
            holder_did=seller_token.seller_did,
            vc_hash=None,
            presentation_verified="allow",
        )
    )

    return {
        "registered": True,
        "merchandise_address": merchandise_address,
        "seller_did": seller_did,
        "dataset_id": dataset_id,
        "tx_hash": tx_hash,
        "register_count": seller_token.register_count,
        "owner_verify": owner_verify,
    }
