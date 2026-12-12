"""HTTP surface for the Stage T+ semantic-tier pipeline.

Two endpoints:

* ``POST /semantic/analyze``
    Multipart upload of a single frame. Returns the SIR JSON. Never
    echoes the frame bytes; the response is purely structured. The
    caller (typically the /provider page on iPhone Safari) is
    responsible for sampling -- this route does not throttle, but it
    does cap the request body size at the publisher's existing
    multipart limit.

* ``POST /semantic/render``
    Body: ``{ "trust_level": "anonymous|...", "sir": {...},
              "image_url": "..." }``. Bearer SellerToken required: the
    /provider page uses it to preview its own upload at every trust
    level. The publisher reads ``image_url`` from its own
    /media/<sha>.<ext> store, runs the trust-aware renderer, and ships
    the resulting payload (text + optional masked image bytes inline
    as base64). For low-trust viewers no image bytes are attached at
    all -- the renderer enforces fail-closed regardless of what the
    caller asked for.

* ``POST /semantic/render_url``
    Body: ``{ "dataset_id": "...", "image_url": "...",
              "trust_level": "..." }``. Bearer ViewerToken for that
    dataset required. The trust level is derived on the server from
    the token's ``allowed_views``; ``trust_level`` in the body can
    only lower it.

Neither route makes an HTTP request for ``image_url``. Only a path of
the form ``/media/<sha256>.<ext>`` is accepted, and the file is read
straight from the media store, so the routes cannot be used to reach
other hosts or internal services (SSRF).

Both endpoints stay deliberately minimal: in production the actual
viewer route (`/viewer`) calls into the same renderer directly with
the ViewerToken context, so /semantic/* is mostly a dev affordance
to exercise the pipeline without round-tripping through the wallet
flow. Audit logging is the caller's responsibility -- when used
from a production code path, wrap with the existing audit_repo.write().

This module deliberately doesn't expose any way to short-circuit
the SemanticAnalyzer or to send raw frames to a low-trust viewer.
The entire point of the pipeline is that those guarantees are
unsidesteppable.
"""
from __future__ import annotations

import logging
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional
from urllib.parse import urlsplit

from fastapi import APIRouter, File, Form, Header, HTTPException, UploadFile
from pydantic import BaseModel, Field

from audit.models import AuditLogRecord
from audit.repository import SQLiteAuditRepository
from publisher.app.semantic_analyzer import (
    SemanticAnalyzer,
    SemanticAnalyzerError,
)
from publisher.app.sir_models import (
    SemanticIntermediateRepresentation,
    ViewerTrustLevel,
)
from publisher.app.ssi.state import SSIStateStore
from publisher.app.trust_aware_renderer import RenderedOutput, TrustAwareRenderer
from publisher.app.trust_policy import OutputKind, TrustPolicyEngine


logger = logging.getLogger(__name__)


# Only images the renderer can work with. Video and SVG are refused.
_IMAGE_CONTENT_TYPES = {
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".gif": "image/gif",
    ".webp": "image/webp",
}
_MEDIA_PATH_RE = re.compile(r"^/media/([0-9a-f]{64})(\.[a-z0-9]+)$")

_TRUST_ORDER = [
    ViewerTrustLevel.ANONYMOUS,
    ViewerTrustLevel.LOW,
    ViewerTrustLevel.MEDIUM,
    ViewerTrustLevel.HIGH,
    ViewerTrustLevel.OWNER,
    ViewerTrustLevel.ADMIN,
]


def trust_from_allowed_views(allowed_views: list[str]) -> ViewerTrustLevel:
    """Map a ViewerToken's allowed_views to a trust level. Same table
    as /viewer's deriveTrustLevel(); unknown labels -> ANONYMOUS."""
    v = set(allowed_views or [])
    if "video" in v:
        return ViewerTrustLevel.HIGH
    if "image" in v or "image_redacted" in v:
        return ViewerTrustLevel.MEDIUM
    if "description_summary" in v or "description_full" in v:
        return ViewerTrustLevel.LOW
    return ViewerTrustLevel.ANONYMOUS


def _lower_trust(granted: ViewerTrustLevel, requested: Optional[str]) -> ViewerTrustLevel:
    """The caller may ask for a lower level than the token grants,
    never a higher one. Unknown requested values are ignored."""
    if not requested:
        return granted
    try:
        req = ViewerTrustLevel(requested)
    except ValueError:
        return ViewerTrustLevel.ANONYMOUS
    return req if _TRUST_ORDER.index(req) < _TRUST_ORDER.index(granted) else granted


def _bearer(authorization: Optional[str]) -> str:
    if not authorization:
        raise HTTPException(status_code=401, detail="missing_authorization_header")
    scheme, _, token = authorization.partition(" ")
    if scheme.lower() != "bearer" or not token:
        raise HTTPException(status_code=401, detail="invalid_authorization_header")
    return token


def _token_error(kind: str, reason: str) -> HTTPException:
    status = 403 if reason in ("dataset_mismatch", "dataset_not_licensed") else 401
    return HTTPException(status_code=status, detail=f"{kind}_token_{reason}")


class _LocalMedia:
    """Resolve an image_url to a file in the publisher's media store.

    Accepts an absolute or relative URL whose path is
    ``/media/<sha256>.<ext>``; the host part is ignored because the
    bytes come from disk, never from the network. Anything else is
    rejected with 400.
    """

    def __init__(self, store_path: str) -> None:
        self._base = Path(store_path).resolve()

    def read(self, image_url: str) -> tuple[Optional[bytes], Optional[str]]:
        """Return (bytes, content_type). (None, None) when the URL is
        well-formed but the file is missing."""
        try:
            path = urlsplit(image_url).path
        except ValueError:
            path = ""
        m = _MEDIA_PATH_RE.match(path)
        if not m or m.group(2) not in _IMAGE_CONTENT_TYPES:
            raise HTTPException(status_code=400, detail="image_url_not_local_media")
        name = m.group(1) + m.group(2)
        file = self._base / name
        if not file.is_file():
            return None, None
        return file.read_bytes(), _IMAGE_CONTENT_TYPES[m.group(2)]


class _RenderRequest(BaseModel):
    """Body of POST /semantic/render."""

    trust_level: Optional[str] = Field(
        default=None,
        description=(
            "Viewer trust level. Unknown / missing values collapse to "
            "anonymous (fail-closed)."
        ),
    )
    sir: dict[str, Any] = Field(
        default_factory=dict,
        description="Semantic intermediate representation as JSON.",
    )
    image_url: Optional[str] = Field(
        default=None,
        description=(
            "Optional /media/<sha>.<ext> URL the publisher can fetch as "
            "the source frame. Omit when the caller wants text-only "
            "output. The renderer never returns image bytes for "
            "low-trust viewers, regardless of this field."
        ),
    )


class _RenderUrlRequest(BaseModel):
    """Body of POST /semantic/render_url. One-shot variant used by
    /viewer: instead of supplying an SIR, ask the publisher to fetch
    the URL, analyze it, and render in one call."""

    dataset_id: str
    image_url: str
    trust_level: Optional[str] = Field(
        default=None,
        description=(
            "Optional. Can only lower the level derived from the "
            "ViewerToken, never raise it."
        ),
    )
    source_device_id: Optional[str] = None


def _serialize_rendered(out) -> dict[str, Any]:
    """Common JSON shape for /semantic/render and /semantic/render_url.
    Image bytes ride along as base64 only when actually produced; we
    never include the input source URL in the response so a leaked
    log line can't be replayed to fetch the original."""
    body: dict[str, Any] = {
        "trust_level": out.trust_level.value,
        "granted_kinds": [k.value for k in out.granted_kinds],
        "text_summary": out.text_summary,
        "event_list": list(out.event_list),
        "rationale": out.rationale,
        "audit_required": out.audit_required,
    }
    if out.image_bytes is not None:
        body["image_b64"] = base64.b64encode(out.image_bytes).decode("ascii")
        body["image_content_type"] = out.image_content_type
    return body


def build_router(
    *,
    analyzer: SemanticAnalyzer,
    policy_engine: TrustPolicyEngine,
    renderer: TrustAwareRenderer,
    ssi_state: SSIStateStore,
    media_store_path: str,
    audit_repo: Optional[SQLiteAuditRepository] = None,
) -> APIRouter:
    router = APIRouter()
    media = _LocalMedia(media_store_path)

    def _maybe_audit(
        *,
        action: str,
        out: RenderedOutput,
        sir: SemanticIntermediateRepresentation,
        image_url: Optional[str] = None,
        dataset_id: str = "",
    ) -> None:
        """Write an audit row when the policy flagged the access as
        sensitive (OWNER / ADMIN tier) OR when the renderer actually
        produced an image. Skips when no audit_repo is wired
        (test/standalone mode) so the route stays usable in unit
        tests without a DB.

        Spec invariants encoded:
          - "誰が見たか / いつ見たか / どの trustLevel で見たか /
            originalFrame に近い情報へアクセスしたか / どの policy が
            適用されたか" -- captured here.
          - "原画像・原映像をログに出さない" -- we never write the
            source bytes. We do log the image_url because that is
            the indirection path (publisher-internal /media URL).
            The url alone is not the image; receivers cannot hop
            from this audit row to a frame they wouldn't already
            be entitled to fetch.
        """
        if audit_repo is None:
            return
        if not (out.audit_required or out.image_bytes is not None):
            # No image emitted, no privileged tier -> low-stakes call
            # already covered by web access logs upstream. Skip the DB
            # write to keep the audit table focused on actual
            # disclosures.
            return
        served_image = "yes" if out.image_bytes is not None else "no"
        audit_repo.write(
            AuditLogRecord(
                ts=datetime.now(timezone.utc).isoformat(),
                action=action,
                subject_did=sir.source_device_id or "unknown",
                dataset_id=dataset_id,
                purpose="semantic_render",
                reason=(
                    f"trust={out.trust_level.value};"
                    f"kinds={'+'.join(k.value for k in out.granted_kinds)};"
                    f"image={served_image};"
                    f"audit_required={out.audit_required};"
                    f"rationale={out.rationale}"
                ),
                message_hash=sir.frame_id,
                raw_topic=action,
                holder_did=None,
                vc_hash=None,
                presentation_verified=(
                    "owner_or_admin" if out.audit_required else "policy_only"
                ),
            )
        )

    @router.post("/semantic/analyze")
    async def analyze(
        file: UploadFile = File(...),
        source_device_id: str = Form(default="unknown-device"),
    ) -> dict[str, Any]:
        """Run the configured analyzer on the uploaded frame, return the
        SIR. Never echoes the frame bytes."""
        body = await file.read()
        if not body:
            raise HTTPException(status_code=400, detail="empty_frame")
        try:
            sir = analyzer.analyze(image_bytes=body, source_device_id=source_device_id)
        except SemanticAnalyzerError as exc:
            logger.warning("semantic analyze failed: %s", exc)
            sir = SemanticIntermediateRepresentation.empty(
                frame_id="unanalysable",
                source_device_id=source_device_id,
                analyzer_version=getattr(analyzer, "name", "unknown"),
            )
        return sir.model_dump(mode="json")

    @router.post("/semantic/render_url")
    def render_url(
        req: _RenderUrlRequest,
        authorization: Optional[str] = Header(default=None),
    ) -> dict[str, Any]:
        """One-shot helper: read ``image_url`` from the media store,
        analyze, render. Used by /viewer when it has a row's image_url
        and just wants the trust-aware payload back. Saves the client
        a round trip vs calling /semantic/analyze + /semantic/render
        sequentially. A missing file or analyzer failure falls through
        to text-only output -- the caller never gets raw frame bytes
        back.

        The trust level comes from the ViewerToken, not from the body,
        so a caller cannot ask for a higher tier than it bought."""
        token = _bearer(authorization)
        vt, reason = ssi_state.check_viewer_token(token, dataset_id=req.dataset_id)
        if vt is None:
            raise _token_error("viewer", reason)
        trust = _lower_trust(trust_from_allowed_views(vt.allowed_views), req.trust_level)

        if not req.image_url:
            raise HTTPException(status_code=400, detail="image_url_required")
        image_bytes, image_content_type = media.read(req.image_url)
        if image_bytes is None:
            logger.warning("/semantic/render_url: media not found: %s", req.image_url)
            # Render with an empty SIR so the receiver sees "analysis
            # unavailable" in text form.
            sir = SemanticIntermediateRepresentation.empty(
                frame_id="fetch-failed",
                source_device_id="render-url",
                analyzer_version=getattr(analyzer, "name", "unknown"),
            )
            policy = policy_engine.evaluate_safe(viewer_trust=trust, sir=sir)
            out = renderer.render(sir=sir, policy=policy)
            _maybe_audit(
                action="semantic/render_url",
                out=out,
                sir=sir,
                image_url=req.image_url,
                dataset_id=req.dataset_id,
            )
            return _serialize_rendered(out)

        # Analyze locally; analyzer failure becomes the empty-SIR
        # fail-closed shape, same as /semantic/analyze.
        try:
            sir = analyzer.analyze(
                image_bytes=image_bytes,
                source_device_id=req.source_device_id or "render-url",
            )
        except SemanticAnalyzerError as exc:
            logger.warning("/semantic/render_url analyze: %s", exc)
            sir = SemanticIntermediateRepresentation.empty(
                frame_id="analyze-failed",
                source_device_id=req.source_device_id or "render-url",
                analyzer_version=getattr(analyzer, "name", "unknown"),
            )

        policy = policy_engine.evaluate_safe(viewer_trust=trust, sir=sir)
        out = renderer.render(
            sir=sir,
            policy=policy,
            image_bytes=image_bytes,
            image_content_type=image_content_type,
        )
        _maybe_audit(
            action="semantic/render_url",
            out=out,
            sir=sir,
            image_url=req.image_url,
            dataset_id=req.dataset_id,
        )
        return _serialize_rendered(out)

    @router.post("/semantic/render")
    def render(
        req: _RenderRequest,
        authorization: Optional[str] = Header(default=None),
    ) -> dict[str, Any]:
        """Apply the trust-aware policy + renderer to a SIR + optional
        source frame. Returns text/event/optional-base64 image. Image
        bytes are only attached when the policy permits an image kind
        AND the source file exists in the media store.

        Requires a SellerToken: this is the provider's preview of its
        own upload, so any trust level (up to owner) may be asked for."""
        st, reason = ssi_state.check_seller_token(_bearer(authorization))
        if st is None:
            raise _token_error("seller", reason)
        try:
            sir = SemanticIntermediateRepresentation.model_validate(req.sir or {})
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(
                status_code=400, detail=f"invalid_sir: {type(exc).__name__}: {exc}"
            )

        # Optionally read the source bytes from the media store. A
        # missing file is treated as "no image available" -- the
        # renderer demotes to text.
        image_bytes: Optional[bytes] = None
        image_content_type: Optional[str] = None
        if req.image_url:
            image_bytes, image_content_type = media.read(req.image_url)
            if image_bytes is None:
                logger.warning("/semantic/render: media not found: %s", req.image_url)

        policy = policy_engine.evaluate_safe(viewer_trust=req.trust_level, sir=sir)
        out = renderer.render(
            sir=sir,
            policy=policy,
            image_bytes=image_bytes,
            image_content_type=image_content_type,
        )
        _maybe_audit(action="semantic/render", out=out, sir=sir, image_url=req.image_url)
        return _serialize_rendered(out)

    return router
