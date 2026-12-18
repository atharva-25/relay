"""The optional user config file."""

import tomllib
from pathlib import Path

import platformdirs
from pydantic import BaseModel, ConfigDict, Field, PositiveInt, ValidationError

from relay.core.events import Provider
from relay.core.guard import DEFAULT_REFRESH_PERCENT
from relay.core.sync import DEFAULT_SEED_TOKEN_BUDGET


class ConfigError(Exception):
    pass


class ModelDefaults(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # Empty means "the provider's own default".
    claude: str = ""
    codex: str = ""


class ContextSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")

    seed_token_budget: PositiveInt = DEFAULT_SEED_TOKEN_BUDGET
    # Start an agent afresh from the brief once its context window is this full.
    refresh_at_percent: int = Field(default=DEFAULT_REFRESH_PERCENT, ge=1, le=100)


class Config(BaseModel):
    model_config = ConfigDict(extra="forbid")

    default_provider: Provider = "claude"
    models: ModelDefaults = ModelDefaults()
    context: ContextSettings = ContextSettings()

    def default_model(self, provider: Provider) -> str | None:
        return getattr(self.models, provider) or None


def default_config_path() -> Path:
    return Path(platformdirs.user_config_dir("relay")) / "config.toml"


def load_config(path: Path | None = None) -> Config:
    """Read the config file; a missing file means all defaults."""
    path = path or default_config_path()
    try:
        with path.open("rb") as file:
            data = tomllib.load(file)
    except FileNotFoundError:
        return Config()
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"{path} is not valid TOML: {exc}") from exc
    try:
        return Config.model_validate(data)
    except ValidationError as exc:
        raise ConfigError(f"{path} has invalid settings:\n{exc}") from exc
