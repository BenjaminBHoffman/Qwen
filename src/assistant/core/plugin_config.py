"""Each capability's own settings file (``config/<name>.yaml``): written from its commented template the first time,
then validated like every other setting, with mistakes named plainly."""

from __future__ import annotations

from pathlib import Path

import yaml
from pydantic import BaseModel, ValidationError

from .fsutil import write_atomic
from .settings import ConfigError, describe


def load_section[T: BaseModel](path: Path, model: type[T], template: str) -> T:
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        write_atomic(path, template)
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except yaml.YAMLError:
        raise ConfigError(f"{path} isn't valid YAML. Fix it and try again.") from None
    try:
        return model.model_validate(data)
    except ValidationError as exc:
        raise ConfigError(describe(path, exc)) from None
