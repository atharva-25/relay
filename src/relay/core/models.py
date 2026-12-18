"""The models each provider offers, listed once per run, plus the configured defaults."""

import logging
from collections.abc import Mapping

from relay.core.adapters.base import Adapter, ModelInfo, ProviderUnavailable
from relay.core.events import Provider

log = logging.getLogger(__name__)


class ModelRegistry:
    def __init__(
        self, adapters: Mapping[Provider, Adapter], defaults: Mapping[Provider, str | None]
    ) -> None:
        self._adapters = adapters
        self._defaults = defaults
        self._listed: dict[Provider, list[ModelInfo]] = {}
        # Why the last attempt to list a provider's models failed.
        self.unavailable: dict[Provider, str] = {}

    def default(self, provider: Provider) -> str | None:
        return self._defaults.get(provider)

    async def models(self, provider: Provider) -> list[ModelInfo]:
        """The provider's models; only the configured default if it can't be reached."""
        if provider not in self._listed:
            try:
                # Listing can start a provider process, so ask each provider once.
                self._listed[provider] = await self._adapters[provider].list_models()
            except ProviderUnavailable as exc:
                # Not cached: the next /model asks again (e.g. after logging in).
                log.warning("Couldn't list %s models: %s", provider, exc)
                self.unavailable[provider] = str(exc)
                return self._with_default(provider, [])
            self.unavailable.pop(provider, None)
        return self._with_default(provider, self._listed[provider])

    async def grouped(self) -> dict[Provider, list[ModelInfo]]:
        return {provider: await self.models(provider) for provider in self._adapters}

    async def find(self, name: str, *, prefer: Provider) -> tuple[Provider, ModelInfo] | None:
        """The model with this id or display name, looking at `prefer`'s models first."""
        providers = [prefer, *(provider for provider in self._adapters if provider != prefer)]
        for provider in providers:
            for model in await self.models(provider):
                if model.id == name or model.name.casefold() == name.casefold():
                    return provider, model
        return None

    def _with_default(self, provider: Provider, models: list[ModelInfo]) -> list[ModelInfo]:
        default = self.default(provider)
        if default is None or any(model.id == default for model in models):
            return models
        return [ModelInfo(id=default, name=default, description="configured default"), *models]
