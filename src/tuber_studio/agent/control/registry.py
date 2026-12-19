"""Control plane domain registry, Stage-2 compact schemas, and optimistic scope hashing."""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from ...core.control_plane import (
    ControlDomain,
    ControlFieldSpec,
    ControlScope,
    DomainControlProvider,
    compute_scope_hash,
)
from ...live.facade import LiveControlProvider, live_facade
from ...operations import facade as ops_facade
from .system_specs import SystemControlProvider

try:
    from ...persona.control_specs import PersonaControlProvider
except ImportError:  # pragma: no cover - allows isolated branch checks before P2-A merge
    PersonaControlProvider = None  # type: ignore[assignment]


def _runtime_identity_tuple(runtime: Any, scope: ControlScope) -> list[Any]:
    account_id = ""
    browsing = getattr(runtime, "browsing", None)
    if browsing is not None:
        try:
            account_id = str(ops_facade.history_scope(browsing)[0] or "")
        except Exception:
            account_id = ""
    if not account_id:
        account = getattr(runtime, "account", None)
        if account is not None and callable(getattr(account, "status", None)):
            try:
                status = account.status()
                if isinstance(status, dict):
                    account_id = str(status.get("uid") or status.get("account_id") or "")
            except Exception:
                pass

    character = getattr(runtime, "character", None)
    if isinstance(character, dict):
        char_id = str(character.get("id") or "")
        char_ver = int(character.get("version") or 1)
    else:
        char_id = ""
        char_ver = 1
    return [account_id, char_id, char_ver, scope]


def _resolve_live_provider(runtime: Any | None) -> DomainControlProvider:
    if runtime is not None:
        try:
            facade = live_facade(runtime)
            if callable(getattr(facade, "control_provider", None)):
                return facade.control_provider()
        except Exception:
            pass
    return LiveControlProvider()


def _resolve_operations_provider(runtime: Any | None) -> DomainControlProvider | None:
    if runtime is not None:
        facade_factory = getattr(ops_facade, "operations_facade", None)
        if callable(facade_factory):
            try:
                facade = facade_factory(runtime)
                if callable(getattr(facade, "control_provider", None)):
                    return facade.control_provider()
            except Exception:
                pass
        helper = getattr(ops_facade, "operation_control_provider", None)
        if callable(helper):
            try:
                return helper(runtime)
            except Exception:
                pass
    provider_cls = getattr(ops_facade, "OperationsControlProvider", None)
    if callable(provider_cls):
        return provider_cls()
    return None


def _resolve_persona_provider(runtime: Any | None) -> DomainControlProvider | None:
    del runtime
    if callable(PersonaControlProvider):
        return PersonaControlProvider()
    return None


class ControlRegistry:
    """Registry of domain control providers supporting Stage-2 schema slicing and scope locking."""

    def __init__(
        self,
        runtime: Any | None = None,
        *,
        providers: Iterable[DomainControlProvider] | None = None,
    ) -> None:
        self._providers: dict[str, DomainControlProvider] = {}
        if providers is not None:
            for provider in providers:
                self.register(provider)
        else:
            self.register(_resolve_live_provider(runtime))
            if (ops_provider := _resolve_operations_provider(runtime)) is not None:
                self.register(ops_provider)
            if (persona_provider := _resolve_persona_provider(runtime)) is not None:
                self.register(persona_provider)
            self.register(SystemControlProvider())

    @classmethod
    def for_runtime(cls, runtime: Any) -> ControlRegistry:
        """Build a ControlRegistry bound to a Runtime instance."""
        return cls(runtime=runtime)

    def register(self, provider: DomainControlProvider) -> None:
        """Register or replace a domain control provider (extension hook for P1/P2 domains)."""
        self._providers[str(provider.domain)] = provider

    def has_domain(self, domain: str) -> bool:
        return domain in self._providers

    def domains(self) -> tuple[str, ...]:
        return tuple(self._providers.keys())

    def provider(self, domain: str) -> DomainControlProvider:
        if domain not in self._providers:
            raise KeyError(f"未注册控制域：{domain}")
        return self._providers[domain]

    def providers(self) -> dict[str, DomainControlProvider]:
        return dict(self._providers)

    def catalog(self, domains: Iterable[str] | None = None) -> list[ControlFieldSpec]:
        """Return declared ControlFieldSpecs across all or selected domains."""
        selected = list(self._providers) if domains is None else [d for d in domains if d in self._providers]
        specs: list[ControlFieldSpec] = []
        for domain in selected:
            specs.extend(self._providers[domain].specs())
        return specs

    def spec_for(self, domain: ControlDomain | str, target: str) -> ControlFieldSpec | None:
        """Find a single ControlFieldSpec by domain and target path."""
        prov = self._providers.get(str(domain))
        if prov is None:
            return None
        for spec in prov.specs():
            if spec.target == target:
                return spec
        return None

    def domain_schema(self, domains: Iterable[str]) -> dict[str, Any]:
        """Build compact Stage-2 JSON schema strictly limited to requested domains."""
        requested = [d for d in dict.fromkeys(str(x) for x in domains) if d in self._providers]
        domain_entries: dict[str, Any] = {}
        for domain in requested:
            prov = self._providers[domain]
            fields_out: list[dict[str, Any]] = []
            for spec in prov.specs():
                entry: dict[str, Any] = {
                    "target": spec.target,
                    "title": spec.title,
                    "kind": spec.kind,
                    "risk_tier": spec.risk_tier,
                    "allowed_scopes": list(spec.allowed_scopes),
                    "read_only": spec.read_only,
                    "value_schema": spec.value_schema,
                }
                if spec.description:
                    entry["description"] = spec.description
                if spec.settings_href:
                    entry["settings_href"] = spec.settings_href
                fields_out.append(entry)
            domain_entries[domain] = {
                "domain": domain,
                "fields": fields_out,
            }
        return {"domains": domain_entries}

    def snapshot(
        self,
        runtime: Any,
        domains: Iterable[str],
        *,
        scope: ControlScope = "persistent",
    ) -> dict[str, dict[str, Any]]:
        """Read current snapshots ONLY for the requested domains under the given scope."""
        requested = [d for d in dict.fromkeys(str(x) for x in domains) if d in self._providers]
        return {
            domain: self._providers[domain].read_snapshot(runtime, scope=scope)
            for domain in requested
        }

    def scope_hash(
        self,
        runtime: Any,
        domains: Iterable[str],
        *,
        scope: ControlScope = "persistent",
    ) -> str:
        """Compute deterministic optimistic lock hash over identity and requested domain snapshots."""
        requested = sorted({str(d) for d in domains if d in self._providers})
        snapshots = {
            domain: getattr(self._providers[domain], "scope_snapshot", self._providers[domain].read_snapshot)(
                runtime, scope=scope,
            )
            for domain in requested
        }
        identity = _runtime_identity_tuple(runtime, scope)
        return compute_scope_hash(identity, snapshots)

    def all_registered_bindings(self) -> dict[str, ControlFieldSpec]:
        """Return mapping of `ModelClass.field_name` -> ControlFieldSpec for architecture reflection guards."""
        bindings: dict[str, ControlFieldSpec] = {}
        for prov in self._providers.values():
            for spec in prov.specs():
                if spec.model_binding:
                    bindings[spec.model_binding] = spec
        return bindings
