"""Provider-neutral interface for "transcribe this page image" calls.

A request normally carries one page. A *batched* request carries several pages
(``TranscriptionRequest.pages``), each with a text label ("Page 5") that the
provider sends right before the image. Labelling each image, rather than letting
the model count them, is what lets ``service.py`` split the reply back into
pages reliably.
"""

from __future__ import annotations

import abc
import time
from dataclasses import dataclass, field, replace

from ..config import env_status
from ..jsonfile import clean_text
from . import catalog
from .prompts import schema_instructions


class ProviderError(Exception):
    """A provider call failed (bad credentials, refusal, network, ...)."""


class ProviderNotConfigured(ProviderError):
    pass


class SchemaRejected(ProviderError):
    """The provider refused the output schema itself (too large or complex for it), not the page."""


@dataclass
class PageImage:
    """One page of a batched request."""

    image: bytes
    mime_type: str
    #: text sent right before the image, e.g. "Page 5" (1-based, as the user sees it)
    label: str


@dataclass
class TranscriptionRequest:
    image: bytes  # empty = text only (e.g. drafting a schema without a sample page)
    mime_type: str  # "image/png" or "image/jpeg"
    system_prompt: str
    user_prompt: str
    model: str | None = None  # None -> provider default
    max_output_tokens: int = 16000
    #: structured extraction: a normalized JSON Schema the reply must follow (see ``extract.provider_schema``).
    #: Providers enforce it natively where they can, otherwise put it in the prompt (``system_with_schema``).
    output_schema: dict | None = None

    def system_with_schema(self) -> str:
        """The system prompt, plus the schema spelled out for models that can't enforce it natively."""
        return self.system_prompt + (schema_instructions(self.output_schema) if self.output_schema else "")

    #: several pages in one request; when set, these are sent instead of ``image``
    pages: list[PageImage] = field(default_factory=list)

    def page_images(self) -> list[PageImage]:
        """The images to send, in order. A single-page request has one unlabelled image, a text-only one none."""
        if self.pages:
            return self.pages
        return [PageImage(self.image, self.mime_type, "")] if self.image else []  # no image: a text-only request


@dataclass
class TranscriptionResult:
    text: str
    provider: str
    model: str
    latency_ms: float
    input_tokens: int | None = None
    output_tokens: int | None = None
    stop_reason: str | None = None
    warnings: list[str] = field(default_factory=list)


def request_error(message: str, status: int | None, req: TranscriptionRequest) -> ProviderError:
    """The error for a failed call; :class:`SchemaRejected` when a 400 is about the output schema."""
    rejected = status == 400 and req.output_schema is not None and "schema" in message.lower()
    return (SchemaRejected if rejected else ProviderError)(message)


class Provider(abc.ABC):
    #: stable identifier used in URLs / cache keys
    id: str
    #: human readable name for the UI
    label: str
    #: example model names shown as suggestions in the UI
    suggested_models: list[str] = []
    #: what the "model" field means for this provider
    model_hint: str = "Model name"
    #: (ENV_VAR, required, description) - shown on the Providers page
    env_vars: list[tuple[str, bool, str]] = []
    #: where to get credentials
    docs_url: str = ""
    #: whether :meth:`list_models` asks the provider's API (False: deployments you name yourself)
    can_list_models: bool = False

    #: key into ``brands.BRANDS`` for the logo shown in the UI
    brand: str = ""

    def env_status(self) -> list[dict]:
        """Which settings are set (never the values themselves)."""
        return env_status(getattr(self, "settings", None), self.env_vars)

    @property
    @abc.abstractmethod
    def default_model(self) -> str | None: ...

    @abc.abstractmethod
    def missing_settings(self) -> list[str]:
        """Environment variables that must be set before the provider works."""

    @property
    def configured(self) -> bool:
        return not self.missing_settings()

    def schema_support(self, model: str | None) -> tuple[str, str]:
        """How a structured-extraction schema is handled for ``model``: (``ok`` | ``warn``, sentence for the UI)."""
        return "warn", f"{self.label} can't enforce a schema: it's given in the prompt, so check the fields"

    def reset_client(self) -> None:
        """Forget the cached SDK client so the next call picks up changed settings."""
        if hasattr(self, "_client"):
            self._client = None

    async def list_models(self) -> list[str] | None:
        """Model ids the provider says this key can use, or ``None`` if it can't list them.

        Azure/Foundry deployments aren't listable with a data-plane key, so those return ``None``.
        """
        return None

    async def transcribe(self, req: TranscriptionRequest) -> TranscriptionResult:
        missing = self.missing_settings()
        if missing:
            raise ProviderNotConfigured(f"{self.label} is not configured; set {', '.join(missing)}")
        model = (req.model or self.default_model or "").strip()
        if not model:
            raise ProviderError(f"no model given for {self.label}")
        t0 = time.perf_counter()
        try:
            result = await self._transcribe(req, model)
        except SchemaRejected:
            # Every provider caps how complex a schema it enforces, in ways that can't be computed up front
            # (and some OpenAI-compatible servers enforce none). Spelling the schema out still works.
            result = await self._transcribe(
                replace(req, system_prompt=req.system_with_schema(), output_schema=None), model)
            result.warnings.insert(0, "the provider couldn't enforce this schema, so it was given in the prompt; "
                                      "check the fields")
        result.text = clean_text(result.text)
        result.latency_ms = round((time.perf_counter() - t0) * 1000, 1)
        return result

    @abc.abstractmethod
    async def _transcribe(self, req: TranscriptionRequest, model: str) -> TranscriptionResult: ...

    def describe(self) -> dict:
        return {
            "id": self.id,
            "label": self.label,
            "configured": self.configured,
            "missing": self.missing_settings(),
            "default_model": self.default_model,
            "suggested_models": self.suggested_models,
            "model_options": catalog.model_options(self.id, self.suggested_models),
            "model_hint": self.model_hint,
            "env": self.env_status(),
            "docs_url": self.docs_url,
            "brand": self.brand,
            "can_list_models": self.can_list_models,
        }
