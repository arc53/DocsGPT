"""Layered model registry.

Resolves duplicate model ids in YAML load order before asking provider
plugins to register models. A dedicated fallback key can enable a single
backup separately, without adding it to the picker or default candidates.

End-user BYOM (per-user model records in Postgres) is layered on top:
when a lookup arrives with a ``user_id``, the registry consults a
per-user cache first (loaded from the ``user_custom_models`` table on
miss) and falls through to the built-in catalog. A team's principal has
a layer like a person's, holding the team's models (``source="team"``).

Cross-process invalidation: ``ModelRegistry`` is a per-process
singleton, so a CRUD write only evicts the cache in the process that
served it. Other gunicorn workers and Celery workers would otherwise
keep using a deleted/disabled/key-rotated BYOM record indefinitely.
``invalidate_user`` therefore both drops the local layer *and* bumps a
Redis-side version counter; other processes notice the bump on their
next access (after the local TTL window) and reload from Postgres. If
Redis is unreachable the per-process TTL still bounds staleness — pure
TTL semantics, no regression.

Thread safety: the catalog is loaded once per process, under a lock, and the
singleton is published only once it is fully loaded. Concurrent first requests
after a restart therefore all wait for the same load and all see the whole
catalog, including the chosen default when one is available.
"""

from __future__ import annotations

import logging
import threading
import time
import uuid
from collections import defaultdict
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Dict, List, Optional, Tuple
from urllib.parse import urlsplit, urlunsplit

from docsgpt.core.model_settings import AvailableModel, ModelCapabilities, ModelProvider
from docsgpt.core.model_yaml import (
    BUILTIN_MODELS_DIR,
    ProviderCatalog,
    load_model_yamls,
)

if TYPE_CHECKING:
    from docsgpt.core.settings import Settings

logger = logging.getLogger(__name__)

_USER_CACHE_TTL_SECONDS = 60.0
_USER_VERSION_KEY_PREFIX = "byom:registry_version:"

#: Sources of models whose endpoint and key someone typed in (a person's or a team's).
CUSTOM_MODEL_SOURCES = frozenset({"user", "team"})

#: The ``provider:`` of a catalog of OCR models. It has no LLM plugin: its
#: models are price records for the OCR engine, registered without any key.
OCR_PROVIDER = ModelProvider.OCR.value


def _is_ocr(model: object) -> bool:
    """Whether a catalog model is an OCR model (``kind: ocr``) rather than one to chat with."""
    return getattr(model, "kind", "chat") == "ocr"


def is_custom_source(model: object) -> bool:
    """Whether ``model`` is a custom model: a person's or a team's, not the operator's catalog.

    Anyone can add one (a team takes no more than creating it), so its endpoint is untrusted and
    every dispatch-time guard (base URL re-check, pinned client, own-key rule) must cover it.

    Args:
        model: An ``AvailableModel`` or anything with a ``source`` attribute; ``None`` is not custom.

    Returns:
        bool: True for ``source`` ``"user"`` or ``"team"``.
    """
    return getattr(model, "source", "builtin") in CUSTOM_MODEL_SOURCES


def hosted_endpoint_disabled(url: str) -> bool:
    """Apply the instance's hosted-model policy to custom model aliases too."""
    from docsgpt.core.settings import settings
    from docsgpt.llm.credential_scope import hosted_docsgpt_endpoint
    from docsgpt.llm.providers import PROVIDERS_BY_NAME

    return hosted_docsgpt_endpoint(url) and not PROVIDERS_BY_NAME["docsgpt"].is_enabled(settings)


def model_destination_error(model: AvailableModel, settings: "Settings") -> Optional[str]:
    """Recheck destination policies that may have changed since registration."""
    from docsgpt.llm.providers import PROVIDERS_BY_NAME

    # OPENAI_BASE_URL suppresses the cloud catalog. A cached entry with no URL
    # would otherwise inherit the newly configured server in the OpenAI client.
    if model.provider == ModelProvider.OPENAI and model.base_url is None and settings.OPENAI_BASE_URL:
        return "the OpenAI catalog is disabled by OPENAI_BASE_URL."
    if model.hosted_docsgpt and not PROVIDERS_BY_NAME["docsgpt"].is_enabled(settings):
        return "hosted DocsGPT is disabled."
    return None


class ModelRegistry:
    """Singleton registry of available models.

    The first call builds the instance and loads the catalog while holding
    ``_lock``; concurrent callers wait for it. ``_instance`` is assigned only
    after the load succeeded, so a caller never gets a half-loaded registry,
    and a load that raises publishes nothing and is retried by the next call.
    """

    _instance: Optional["ModelRegistry"] = None
    _initialized: bool = False
    _lock = threading.Lock()

    def __new__(cls):
        instance = cls._instance
        if instance is not None and cls._initialized:
            return instance
        with cls._lock:
            if cls._instance is None or not cls._initialized:
                instance = super().__new__(cls)
                instance._setup()
                cls._instance = instance
                cls._initialized = True
            return cls._instance

    def __init__(self):
        # Everything happens in ``__new__`` under the lock; ``__init__`` runs
        # on every ``ModelRegistry()`` call and must not touch shared state.
        pass

    def _setup(self) -> None:
        """Initialise the per-instance state and load the catalog."""
        self.models: Dict[str, AvailableModel] = {}
        # OCR models (``kind: ocr``), kept apart from ``models`` so that no
        # listing, lookup or default of models to chat with can return one.
        self.ocr_models: Dict[str, AvailableModel] = {}
        self.default_model_id: Optional[str] = None
        # Per-user BYOM cache. Each entry is
        # ``(layer, version_at_load, loaded_at_monotonic)``:
        #   * ``layer`` — {model_id: AvailableModel}
        #   * ``version_at_load`` — Redis-side counter snapshot at
        #     reload time, or ``None`` if Redis was unreachable
        #   * ``loaded_at_monotonic`` — for TTL bookkeeping
        # Populated lazily, evicted by TTL + cross-process
        # invalidation (see ``invalidate_user``).
        self._user_models: Dict[
            str,
            Tuple[Dict[str, AvailableModel], Optional[int], float],
        ] = {}
        self._load_models()

    @classmethod
    def get_instance(cls) -> "ModelRegistry":
        return cls()

    @classmethod
    def reset(cls) -> None:
        """Clear the singleton. Intended for test fixtures."""
        with cls._lock:
            cls._instance = None
            cls._initialized = False

    @classmethod
    def invalidate_user(cls, user_id: str) -> None:
        """Drop the cached per-user model layer for ``user_id``.

        Called by the BYOM REST routes after every create/update/delete.
        Two effects:

        * Local: pop the entry from this process's cache so the next
          lookup re-reads from Postgres immediately.
        * Cross-process: ``INCR`` a Redis-side version counter for this
          user. Other gunicorn/Celery processes notice the counter
          changed on their next TTL-driven recheck (see
          ``_user_models_for``) and reload. If Redis is unreachable we
          log and continue — local invalidation still happened, and
          peers fall back to TTL-only staleness bounds.
        """
        if cls._instance is not None:
            cls._instance._user_models.pop(user_id, None)
        try:
            from docsgpt.cache import get_redis_instance

            client = get_redis_instance()
            if client is not None:
                client.incr(_USER_VERSION_KEY_PREFIX + user_id)
        except Exception as e:
            logger.warning(
                "BYOM invalidate: failed to publish version bump for "
                "user %s (Redis unreachable?): %s",
                user_id,
                e,
            )

    @classmethod
    def _read_user_version(cls, user_id: str) -> Optional[int]:
        """Return the Redis-side invalidation counter for ``user_id``.

        ``0`` if the key has never been bumped; ``None`` if Redis is
        unreachable or the read failed (callers fall back to TTL-only
        staleness in that case).
        """
        try:
            from docsgpt.cache import get_redis_instance

            client = get_redis_instance()
            if client is None:
                return None
            raw = client.get(_USER_VERSION_KEY_PREFIX + user_id)
            if raw is None:
                return 0
            return int(raw)
        except Exception:
            return None

    def _load_models(self) -> None:
        """Build the regular, OCR and fallback destinations from the same YAML snapshot."""
        from docsgpt.core.settings import settings

        catalogs = _load_catalogs(settings)
        models = _chat_models(settings, catalogs)
        self._fallback_only_model = _fallback_only_model(settings, catalogs, models)
        self.default_model_id = resolve_default_model_id(settings, models)
        self.models = models
        self.ocr_models = _ocr_models(catalogs)

        logger.info(
            "ModelRegistry loaded %d models and %d OCR models, default: %s",
            len(self.models),
            len(self.ocr_models),
            self.default_model_id,
        )

    @staticmethod
    def _parse_model_names(llm_name: str) -> List[str]:
        return _parse_model_names(llm_name)

    # Per-user (BYOM) layer

    def _user_models_for(self, user_id: str) -> Dict[str, AvailableModel]:
        """Return the user's BYOM models keyed by registry id (UUID).

        Loaded lazily from Postgres on first access; cached subject to
        a per-process TTL (``_USER_CACHE_TTL_SECONDS``) and a Redis-
        backed version counter for cross-process invalidation. The TTL
        bounds staleness even when Redis is unreachable, while the
        version stamp lets peers refresh without a DB read on the
        common case (no invalidation since last load). Decryption
        failures and DB errors yield an empty layer (logged) — the
        user simply doesn't see their custom models on this request,
        never a 500.
        """
        cached = self._user_models.get(user_id)
        now = time.monotonic()

        if cached is not None:
            layer, cached_version, loaded_at = cached
            if (now - loaded_at) < _USER_CACHE_TTL_SECONDS:
                return layer
            # TTL elapsed: peek at the cross-process counter. If it
            # matches what we saw at load time, no invalidation has
            # happened — extend the TTL without touching Postgres. If
            # Redis is unreachable (``current_version is None``) we
            # fall through to a real reload, which keeps staleness
            # bounded to the TTL.
            current_version = self._read_user_version(user_id)
            if (
                current_version is not None
                and cached_version is not None
                and current_version == cached_version
            ):
                self._user_models[user_id] = (layer, cached_version, now)
                return layer

        # Capture the counter *before* the DB read so a CRUD that lands
        # mid-reload doesn't get masked: the next access will see a
        # newer version and reload again.
        version_before_read = self._read_user_version(user_id)

        layer: Dict[str, AvailableModel] = {}
        try:
            from docsgpt.llm.credential_scope import valid_model_endpoint
            from docsgpt.storage.db.repositories.user_custom_models import (
                UserCustomModelsRepository,
            )
            from docsgpt.storage.db.session import db_readonly

            from docsgpt.workspaces.principal import is_principal_id

            # A team's principal owns the team's models; pickers group them apart from a person's own.
            source = "team" if is_principal_id(user_id) else "user"
            with db_readonly() as conn:
                repo = UserCustomModelsRepository(conn)
                rows = repo.list_for_user(user_id)
                for row in rows:
                    # Older imports could save incomplete models. Skip just that row so
                    # other models in this workspace stay available.
                    upstream = row.get("upstream_model_id")
                    if (
                        not valid_model_endpoint(row.get("base_url"))
                        or not isinstance(upstream, str)
                        or not upstream.strip()
                    ):
                        logger.warning("Skipping model %s with an incomplete endpoint or model ID", row.get("id"))
                        continue
                    if hosted_endpoint_disabled(row["base_url"]):
                        continue
                    api_key = repo._decrypt_api_key(
                        row.get("api_key_encrypted", ""), user_id
                    )
                    if not isinstance(api_key, str) or not api_key.strip():
                        # SECURITY: do NOT register an unroutable BYOM
                        # record. If we did, LLMCreator would fall back
                        # to the caller-passed api_key (settings.API_KEY
                        # for openai_compatible) and POST it to the
                        # user-supplied base_url — leaking the instance
                        # credential to the user's chosen endpoint.
                        # Most likely cause is ENCRYPTION_SECRET_KEY
                        # having rotated; user must re-save the model.
                        logger.warning(
                            "user_custom_models: skipping model %s for "
                            "user %s — api_key missing or unreadable "
                            "(rotated ENCRYPTION_SECRET_KEY?). Re-save "
                            "the model to recover.",
                            row.get("id"),
                            user_id,
                        )
                        continue
                    caps_raw = row.get("capabilities") or {}
                    # Stored attachments may be aliases (``image``) or
                    # raw MIME types. Built-in YAML models expand at
                    # load time; mirror that here so downstream MIME-
                    # type comparisons (handlers/base.prepare_messages)
                    # match concrete types like ``image/png`` rather
                    # than the bare alias.
                    from docsgpt.core.model_yaml import (
                        expand_attachments_lenient,
                    )

                    raw_attachments = caps_raw.get("attachments", []) or []
                    expanded_attachments = expand_attachments_lenient(
                        raw_attachments,
                        f"user_custom_models[user={user_id}, model={row.get('id')}]",
                    )
                    caps = ModelCapabilities(
                        supports_tools=bool(caps_raw.get("supports_tools", False)),
                        supports_structured_output=bool(
                            caps_raw.get("supports_structured_output", True)
                        ),
                        supports_streaming=bool(
                            caps_raw.get("supports_streaming", True)
                        ),
                        supported_attachment_types=expanded_attachments,
                        context_window=int(
                            caps_raw.get("context_window") or 128000
                        ),
                        reasoning_effort=caps_raw.get("reasoning_effort"),
                        api_flavor=caps_raw.get(
                            "api_flavor", "chat_completions"
                        ),
                        tool_result_images=caps_raw.get("tool_result_images"),
                    )
                    model_id = str(row["id"])
                    layer[model_id] = AvailableModel(
                        id=model_id,
                        provider=ModelProvider.OPENAI_COMPATIBLE,
                        display_name=row["display_name"],
                        description=row.get("description") or "",
                        capabilities=caps,
                        enabled=bool(row.get("enabled", True)),
                        base_url=row["base_url"],
                        upstream_model_id=row["upstream_model_id"],
                        source=source,
                        api_key=api_key,
                    )
        except Exception as e:
            logger.warning(
                "user_custom_models: failed to load layer for user %s: %s",
                user_id,
                e,
            )
            layer = {}

        self._user_models[user_id] = (layer, version_before_read, now)
        return layer

    # Lookup API. ``user_id`` enables the BYOM per-user layer; without
    # it, callers see only the built-in + operator catalog.

    def get_model(
        self, model_id: str, user_id: Optional[str] = None
    ) -> Optional[AvailableModel]:
        if user_id:
            user_layer = self._user_models_for(user_id)
            if model_id in user_layer:
                return user_layer[model_id]
        return self.models.get(model_id)

    def get_dispatch_model(self, model_id: str, user_id: Optional[str] = None) -> Optional[AvailableModel]:
        """Resolve the selected model, reloading a cached custom destination before using its credentials.

        A different worker may have removed, disabled or edited it during a pause. The normal TTL remains
        useful for listings, capability checks and token budgets, but must not authorize an outbound request.

        Args:
            model_id: The selected registry id.
            user_id: The account that owns the model, including a team principal for team models.

        Returns:
            The current model in that account, or None if it is no longer available.
        """
        cached = self._user_models.get(user_id) if user_id else None
        if cached and model_id in cached[0]:
            self._user_models.pop(user_id, None)
        return self.get_model(model_id, user_id=user_id)

    def get_global_fallback_model(self, settings: "Settings") -> Optional[AvailableModel]:
        """Look up the deployment backup for the configured provider and model id.

        User and team models resolve separately under their owner and always carry their own key.

        Args:
            settings: Current fallback settings and hosted-model policy.

        Returns:
            The model that scopes the dedicated backup key, or None if it is unavailable.
        """
        name = settings.FALLBACK_LLM_NAME
        provider = (settings.FALLBACK_LLM_PROVIDER or "").lower()
        model = self.models.get(name) or self._fallback_only_model
        if not model or model.id != name or model.provider != provider or not model.enabled:
            return None
        if model_destination_error(model, settings):
            return None
        return model

    def get_all_models(
        self, user_id: Optional[str] = None
    ) -> List[AvailableModel]:
        out = list(self.models.values())
        if user_id:
            out.extend(self._user_models_for(user_id).values())
        return out

    def get_enabled_models(
        self, user_id: Optional[str] = None
    ) -> List[AvailableModel]:
        """The models to offer: enabled, and not ``hidden`` unless one is the default.

        The default can only be hidden when ``LLM_NAME`` names it, and a chat
        starts on it only if it is offered.

        Args:
            user_id: The account whose custom models to add; those are never hidden.
        """
        out = [m for m in self.models.values() if m.enabled and (not m.hidden or m.id == self.default_model_id)]
        if user_id:
            out.extend(
                m for m in self._user_models_for(user_id).values() if m.enabled
            )
        return out

    def get_hidden_models(self) -> List[AvailableModel]:
        """The catalog models that run but are not offered, so an editor can still name a saved one."""
        return [m for m in self.models.values() if m.enabled and m.hidden and m.id != self.default_model_id]

    def model_exists(
        self, model_id: str, user_id: Optional[str] = None
    ) -> bool:
        if user_id and model_id in self._user_models_for(user_id):
            return True
        return model_id in self.models

    # OCR models. Every method above is about models to chat with and never
    # returns one of these.

    def get_ocr_model(self, model_id: Optional[str]) -> Optional[AvailableModel]:
        """The OCR model registered under ``model_id``, or ``None``.

        Args:
            model_id: A registry id, such as ``novita/deepseek/deepseek-ocr-2``.
        """
        return self.ocr_models.get(str(model_id)) if model_id else None

    def is_ocr_model(self, model_id: Optional[str]) -> bool:
        """Whether ``model_id`` names an OCR model and no model to chat with.

        Args:
            model_id: A registry id.
        """
        return bool(model_id) and str(model_id) in self.ocr_models and str(model_id) not in self.models


def _parse_model_names(llm_name: Optional[str]) -> List[str]:
    """Split a comma-separated ``LLM_NAME`` into model ids."""
    if not llm_name:
        return []
    return [name.strip() for name in llm_name.split(",") if name.strip()]


def load_catalog_models(settings: "Settings") -> Dict[str, AvailableModel]:
    """Build the deployment-wide catalog of models to chat with for ``settings``.

    Loads the built-in YAMLs plus ``MODELS_CONFIG_DIR``, then asks each enabled
    provider plugin which models it contributes. Per-user (BYOM) models are not
    included, and neither are OCR models (:func:`load_ocr_models`).

    Args:
        settings: The settings to build the catalog from.

    Returns:
        Registered models keyed by id, in provider order (``docsgpt-local``
        first whenever the DocsGPT provider is enabled).

    Raises:
        ValueError: A YAML names a provider no plugin is registered under.
    """
    return _chat_models(settings, _load_catalogs(settings))


def load_ocr_models(settings: "Settings") -> Dict[str, AvailableModel]:
    """Build the catalog of OCR models (``kind: ocr``) for ``settings``.

    They come from the same YAMLs as the chat catalog: every model of a
    ``provider: ocr`` file, and any model another provider's file declares
    ``kind: ocr``. An OCR model is a price record for the OCR engine, which
    holds its own endpoint and key (``OCR_*``), so it registers whether or not
    its provider has a key.

    Args:
        settings: The settings to build the catalog from.

    Returns:
        OCR models keyed by id; a later file wins on a duplicate id.
    """
    return _ocr_models(_load_catalogs(settings))


def _ocr_models(catalogs: List[ProviderCatalog]) -> Dict[str, AvailableModel]:
    """The ``kind: ocr`` models of ``catalogs``, keyed by id (later wins)."""
    return {model.id: model for catalog in catalogs for model in catalog.models if _is_ocr(model)}


def _load_catalogs(settings: "Settings") -> List[ProviderCatalog]:
    """Parse the built-in model YAMLs and those of ``MODELS_CONFIG_DIR``, in that order."""
    from pathlib import Path

    directories = [BUILTIN_MODELS_DIR]
    operator_dir = settings.MODELS_CONFIG_DIR
    if operator_dir:
        op_path = Path(operator_dir)
        if not op_path.exists():
            logger.warning(
                "MODELS_CONFIG_DIR=%s does not exist; no operator "
                "model YAMLs will be loaded.",
                operator_dir,
            )
        elif not op_path.is_dir():
            logger.warning(
                "MODELS_CONFIG_DIR=%s is not a directory; no operator "
                "model YAMLs will be loaded.",
                operator_dir,
            )
        else:
            directories.append(op_path)

    return load_model_yamls(directories)


def _plaintext_blocked(model: AvailableModel, settings: "Settings") -> bool:
    """Whether dispatch would refuse to send a deployment model's key to its configured URL."""
    from docsgpt.llm.credential_scope import plaintext_allowed

    if not model.base_url or model.keyless:
        return False
    return not plaintext_allowed(model.base_url, allow_plaintext=settings.LLM_ALLOW_PLAINTEXT_ENDPOINTS)


def _catalog_definitions(settings: "Settings", catalogs: List[ProviderCatalog]) -> Dict[str, AvailableModel]:
    """Choose the last definition of each id before any provider or credential checks.

    Local server names replace stock chat models. Operator files still take precedence
    over those names, and an OCR id is never available for dynamic chat registration.
    """
    from docsgpt.llm.providers.openai_compatible import local_model_names

    local = set(local_model_names(settings))
    definitions = {}
    for catalog in catalogs:
        builtin = catalog.source_path and catalog.source_path.parent == BUILTIN_MODELS_DIR
        for model in catalog.models:
            if builtin and model.id in local and not _is_ocr(model):
                continue
            definitions[model.id] = model
    return definitions


def _fallback_only_model(
    settings: "Settings", catalogs: List[ProviderCatalog], models: Dict[str, AvailableModel]
) -> Optional[AvailableModel]:
    """Resolve an operator backup outside the picker without bypassing a catalog declaration.

    A dedicated key can enable the named model of a fixed-endpoint provider for fallback alone.
    Only a genuinely unlisted name can use the provider endpoint without a catalog entry.

    Args:
        settings: Deployment settings, including the operator's backup.
        catalogs: The same ordered definitions used to build the picker.
        models: Already registered chat models, which resolve through the regular lookup.

    Returns:
        A model reserved for global fallback, or None if no additional model is eligible.
    """
    from docsgpt.llm.credential_scope import provider_endpoint, valid_model_endpoint
    from docsgpt.llm.providers import PROVIDERS_BY_NAME
    from docsgpt.llm.providers.openai_compatible import local_model_names

    name = settings.FALLBACK_LLM_NAME
    if not isinstance(name, str) or not name or name in models or name in ("docsgpt", "docsgpt-local"):
        return None
    try:
        uuid.UUID(name)
    except ValueError:
        pass
    else:
        return None  # A missing user's model is never a provider model.

    provider = (settings.FALLBACK_LLM_PROVIDER or "").lower()
    plugin = PROVIDERS_BY_NAME.get(provider)
    if not plugin or not plugin.api_key_setting:
        return None
    definition = _catalog_definitions(settings, catalogs).get(name)
    if definition:
        if _is_ocr(definition) or not definition.enabled or definition.provider != provider:
            return None
        # Retry only the missing provider key. The same catalog precedence, filters,
        # hosted policy and endpoint checks still apply, including to disabled overrides.
        if plugin.is_enabled(settings) or not settings.FALLBACK_LLM_API_KEY:
            return None
        scoped = settings.model_copy(update={plugin.api_key_setting: settings.FALLBACK_LLM_API_KEY})
        model = _chat_models(scoped, catalogs, only=definition).get(name)
        return model if model and model.enabled and model.provider == provider else None

    endpoint = provider_endpoint(provider, settings)
    if name in local_model_names(settings) or not valid_model_endpoint(endpoint):
        return None
    return AvailableModel(
        id=name,
        provider=ModelProvider(provider),
        display_name=name,
        base_url=endpoint,
        capabilities=ModelCapabilities(context_window=settings.DEFAULT_LLM_TOKEN_LIMIT),
    )


def _chat_models(
    settings: "Settings", catalogs: List[ProviderCatalog], *, only: Optional[AvailableModel] = None
) -> Dict[str, AvailableModel]:
    """The models to chat with that the enabled provider plugins make of ``catalogs``.

    Args:
        settings: The deployment settings, optionally with a dedicated backup key.
        catalogs: The YAMLs in load order.
        only: Restrict a backup key to its provider and the selected catalog definition.

    Raises:
        ValueError: A YAML names a provider no plugin is registered under.
    """
    from docsgpt.llm.credential_scope import PLAINTEXT_ENDPOINT_ERROR, model_endpoint_error
    from docsgpt.llm.providers import ALL_PROVIDERS

    definitions = {only.id: only} if only else _catalog_definitions(settings, catalogs)
    catalogs_by_provider: Dict[str, List[ProviderCatalog]] = defaultdict(list)
    plugin_names = {p.name for p in ALL_PROVIDERS}
    for c in catalogs:
        if c.provider == OCR_PROVIDER:
            continue
        if c.provider not in plugin_names:
            raise ValueError(
                f"{c.source_path}: YAML declares unknown provider "
                f"{c.provider!r}; no Provider plugin is registered "
                f"under that name. Known: {sorted(plugin_names)}"
            )

        catalogs_by_provider[c.provider].append(c)

    models: Dict[str, AvailableModel] = {}
    for provider in ALL_PROVIDERS:
        if only and only.provider != provider.name:
            continue
        if not provider.is_enabled(settings):
            continue
        # Keep each id's original position within its provider (and hence the implicit default),
        # but give the plugin only the winning rows, with each row's own catalog metadata.
        group = catalogs_by_provider[provider.name]
        registered: Dict[str, Optional[AvailableModel]] = dict.fromkeys(m.id for c in group for m in c.models)
        selected = []
        for catalog in group:
            rows = [m for m in catalog.models if definitions.get(m.id) is m and not _is_ocr(m)]
            if rows:
                selected.append(catalog.model_copy(update={"models": rows}))
        for model in provider.get_models(settings, selected):
            if only and model.id != only.id:
                continue
            # A dynamic registration cannot replace another provider's declaration, even if unavailable.
            definition = definitions.get(model.id)
            if definition and (_is_ocr(definition) or definition.provider.value != provider.name):
                continue
            error = model_endpoint_error(provider.name, model.base_url)
            if error:
                logger.error("Skipping model %s. %s", model.id, error)
                continue
            if model_destination_error(model, settings):
                continue
            if model.enabled and _plaintext_blocked(model, settings):
                # Keep the key in credential_hosts even when the model cannot be offered or selected.
                logger.error("Disabling model %s. %s", model.id, PLAINTEXT_ENDPOINT_ERROR)
                model = replace(model, enabled=False)
            registered[model.id] = model
        models.update((key, model) for key, model in registered.items() if model is not None)
    return models


def resolve_default_model_id(
    settings: "Settings", models: Dict[str, AvailableModel]
) -> Optional[str]:
    """Choose only an explicitly named model or one unambiguous provider destination.

    A hidden model can be named, but is never picked for its provider. It still runs, so
    its endpoint counts as a possible destination.

    Args:
        settings: The deployment's model settings.
        models: Registered chat models, each bound to its provider and endpoint.

    Returns:
        The default id, or None when the operator needs to make a choice or repair the configuration.
    """
    from docsgpt.llm.credential_scope import valid_model_endpoint

    names = _parse_model_names(settings.LLM_NAME)
    provider = settings.LLM_PROVIDER
    if settings.OPENAI_BASE_URL and provider in ("openai", "openai_compatible", "docsgpt"):
        # A configured server needs a name even if another compatible catalog has a key.
        if not names or not valid_model_endpoint(settings.OPENAI_BASE_URL):
            return None
        return next(
            (
                name for name in names if name in models and models[name].enabled
                and models[name].base_url == settings.OPENAI_BASE_URL
            ),
            None,
        )

    # The old .env-template called the stock hosted model "docsgpt".
    if names == ["docsgpt"] and provider == "docsgpt":
        names = ["docsgpt-local"]
    if names:
        return next((name for name in names if name in models and models[name].enabled), None)

    candidates = [m for m in models.values() if m.enabled and m.provider.value == provider]
    if provider == "openai_compatible" and len({m.base_url for m in candidates}) != 1:
        return None
    return next((m.id for m in candidates if not m.hidden), None)


@dataclass(frozen=True)
class ModelSetupProblem:
    """An operator-facing model configuration finding and its logging level."""

    level: int
    message: str


def _endpoint_choices(models: List[AvailableModel]) -> str:
    """List offered model ids by the endpoint each is sent to, so an operator can tell the vendors apart.

    Args:
        models: One provider's models, each with its own endpoint.

    Returns:
        Up to eight ids for each endpoint, or an empty string without an offered model. The addresses
        leave out what can carry a key: the user info, the query and the fragment.
    """
    by_endpoint: Dict[str, List[str]] = defaultdict(list)
    for model in models:
        if model.enabled and not model.hidden and model.base_url:
            parts = urlsplit(model.base_url)
            endpoint = urlunsplit((parts.scheme, parts.netloc.rpartition("@")[2], parts.path, "", ""))
            by_endpoint[endpoint].append(model.id)
    return "; ".join(f"{', '.join(ids[:8])} at {endpoint}" for endpoint, ids in by_endpoint.items())


def _missing_default_cause(settings: "Settings", models: Dict[str, AvailableModel]) -> str:
    """Explain why the default is unavailable without printing endpoint credentials."""
    from docsgpt.llm.credential_scope import PLAINTEXT_ENDPOINT_ERROR, hosted_docsgpt_endpoint
    from docsgpt.llm.providers import PROVIDERS_BY_NAME

    provider_name = settings.LLM_PROVIDER
    plugin = PROVIDERS_BY_NAME.get(provider_name)
    if plugin is None or plugin.llm_class is None:
        return (
            f"{provider_name!r} is not a known provider (known: {', '.join(sorted(PROVIDERS_BY_NAME))}). "
            "For a local or self-hosted server (Ollama, vLLM, llama.cpp server ...) set LLM_PROVIDER=openai, "
            "OPENAI_BASE_URL and LLM_NAME."
        )
    hosted = PROVIDERS_BY_NAME["docsgpt"]
    names = _parse_model_names(settings.LLM_NAME)
    selected_hosted = "docsgpt-local" in names
    if (selected_hosted or hosted_docsgpt_endpoint(settings.OPENAI_BASE_URL)) and not hosted.is_enabled(settings):
        return (
            "Hosted DocsGPT is disabled. Choose an enabled LLM_NAME or set ENABLE_HOSTED_DOCSGPT=true "
            "to allow prompts, chat history and retrieved text to be sent to https://oai.arc53.com."
        )
    provider_models = [m for m in models.values() if m.provider.value == provider_name]
    candidates = [models[name] for name in names if name in models] if names else provider_models
    if not any(m.enabled for m in candidates) and any(_plaintext_blocked(m, settings) for m in candidates):
        return PLAINTEXT_ENDPOINT_ERROR
    if settings.OPENAI_BASE_URL and provider_name in ("openai", "openai_compatible", "docsgpt"):
        return "Set OPENAI_BASE_URL to a complete HTTP(S) endpoint and LLM_NAME to a model it serves."
    available = [m.id for m in provider_models if m.enabled and not m.hidden]
    if not available and any(m.enabled for m in provider_models):
        return f"Every enabled model for {provider_name} is hidden. Set LLM_NAME to the one to use as the default."
    if provider_name == "openai_compatible":
        choices = _endpoint_choices(provider_models)
        return (
            "Set LLM_NAME to an enabled model id for the intended endpoint. Check that its catalog's "
            "api_key_env is set (for example DEEPSEEK_API_KEY), or set OPENAI_BASE_URL and LLM_NAME "
            f"for your own server.{f' Available ids include: {choices}.' if choices else ''}"
        )
    if not available and plugin.api_key_setting:
        return f"Check API_KEY or {plugin.api_key_setting} and enable a model for {provider_name}."
    choices = f" Available ids include: {', '.join(available[:8])}." if available else ""
    return f"Set LLM_NAME to an enabled model id.{choices}"


def diagnose_model_setup(
    settings: "Settings",
    models: Dict[str, AvailableModel],
    default_model_id: Optional[str],
) -> List[ModelSetupProblem]:
    """Report a missing default even if other providers are available to select explicitly.

    Args:
        settings: Settings used to build the catalog.
        models: The deployment-wide chat catalog.
        default_model_id: The result of resolve_default_model_id.

    Returns:
        An actionable startup and doctor finding, or no findings for a usable default.
    """
    if default_model_id and default_model_id in models and models[default_model_id].enabled:
        return []
    name = f", LLM_NAME={settings.LLM_NAME}" if settings.LLM_NAME else ""
    return [
        ModelSetupProblem(
            level=logging.ERROR,
            message=(
                f"LLM_PROVIDER={settings.LLM_PROVIDER}{name}: no default model is available. "
                f"{_missing_default_cause(settings, models)}"
            ),
        )
    ]


def diagnose_ocr_setup(settings: "Settings", ocr_models: Dict[str, AvailableModel]) -> List[ModelSetupProblem]:
    """Find an OCR setup whose requests would be recorded as costing nothing.

    Reports, as a WARNING and only while OCR is on (``OCR_ENABLED`` or
    ``OCR_ATTACHMENTS_ENABLED``):

    * ``OCR_MODEL`` names an id that is not an OCR model in the catalogs.
    * ``OCR_ENGINE`` is a remote engine with no model of its own to derive
      (one this build does not know) and ``OCR_MODEL`` is unset.
    * The live OCR model has no entry, or an entry with no rate. A local
      engine, and DeepSeek-OCR on a local Ollama or vLLM that ``OCR_MODEL``
      does not name (``own_hardware_model_id``), cost nothing with or without
      an entry, as pricing has it, and are not reported.

    Args:
        settings: The settings the catalog was built from.
        ocr_models: The catalog from :func:`load_ocr_models`.

    Returns:
        The problems found; empty when OCR is off, local or priced.
    """
    from docsgpt.core.ocr_models import (
        configured_ocr_model_id,
        ocr_runs_on_own_hardware,
        own_hardware_model_id,
    )

    if not (settings.OCR_ENABLED or settings.OCR_ATTACHMENTS_ENABLED):
        return []
    model_id = configured_ocr_model_id(settings)
    fallback = getattr(settings, "QUOTA_UNPRICED_RATE_PER_MILLION", None)
    # What an OCR model nobody priced is recorded at: the fallback rate for
    # unpriced models when one is set, else nothing.
    recorded = (
        "OCR requests are charged at QUOTA_UNPRICED_RATE_PER_MILLION, the fallback for unpriced models, "
        "not at a rate of their own"
        if fallback and any(float(rate or 0) > 0 for rate in fallback)
        else "OCR requests are recorded at cost 0 and count toward no spending limit"
    )
    how_to_price = (
        "Add it to a MODELS_CONFIG_DIR YAML with provider: ocr and its rates (cost_per_page, "
        "input_cost_per_million, output_cost_per_million; 0 for an endpoint that costs nothing)."
    )
    if model_id is None:
        if ocr_runs_on_own_hardware(settings):
            return []
        return [
            ModelSetupProblem(
                level=logging.WARNING,
                message=(
                    f"OCR_ENGINE={settings.OCR_ENGINE} sends pages to a remote engine, but no OCR model prices "
                    f"it, so {recorded}. Set OCR_MODEL to the id of its entry (kind: ocr) in the model catalogs."
                ),
            )
        ]
    entry = ocr_models.get(model_id)
    if settings.OCR_MODEL and entry is None:
        return [
            ModelSetupProblem(
                level=logging.WARNING,
                message=(
                    f"OCR_MODEL={settings.OCR_MODEL} is not an OCR model (kind: ocr) in the model catalogs, so "
                    f"{recorded}. {how_to_price}"
                ),
            )
        ]
    from docsgpt.pricing import ocr_rates_declared

    priced = entry is not None and ocr_rates_declared(entry.capabilities) is not None
    if priced or model_id == own_hardware_model_id(settings):
        return []
    missing = "has no rate in the model catalogs" if entry is not None else "is not in the model catalogs"
    return [
        ModelSetupProblem(
            level=logging.WARNING,
            message=(
                f"The OCR model {model_id} {missing}, so {recorded}. {how_to_price}"
            ),
        )
    ]


def check_model_setup(settings: Optional["Settings"] = None) -> List[ModelSetupProblem]:
    """Log the problems :func:`diagnose_model_setup` and :func:`diagnose_ocr_setup` find.

    Called at API and worker startup.

    Builds its own catalog rather than the :class:`ModelRegistry` singleton, so
    it has no effect on later lookups. It never raises: a catalog that fails to
    load is logged and the registry reports it again on first use.

    Args:
        settings: The settings to check; defaults to the process settings.

    Returns:
        The problems found, each already logged at its level.
    """
    if settings is None:
        from docsgpt.core.settings import settings as process_settings

        settings = process_settings
    try:
        models = load_catalog_models(settings)
        problems = diagnose_model_setup(settings, models, resolve_default_model_id(settings, models))
        problems += diagnose_ocr_setup(settings, load_ocr_models(settings))
    except Exception as exc:  # noqa: BLE001 - a startup check must not stop the app from booting
        logger.error("Could not check the model setup: %s", exc)
        return []
    for problem in problems:
        logger.log(problem.level, problem.message)
    return problems
