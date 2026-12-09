import importlib
import pkgutil
from types import ModuleType

from ..errors import ProviderError


def _discover() -> dict[str, ModuleType]:
    found: dict[str, ModuleType] = {}
    for mod in pkgutil.iter_modules(__path__):
        if mod.name.startswith("_") or mod.name == "base":
            continue
        module = importlib.import_module(f"{__name__}.{mod.name}")
        for attr in ("INFO", "fetch"):
            if not hasattr(module, attr):
                raise ProviderError(f"Provider module '{mod.name}' must define '{attr}'.")
        if module.INFO.name != mod.name:
            raise ProviderError(
                f"Provider module '{mod.name}' declares INFO.name '{module.INFO.name}'."
            )
        found[mod.name] = module
    return dict(sorted(found.items()))


PROVIDERS = _discover()


def provider_names() -> tuple[str, ...]:
    return tuple(PROVIDERS)


def get_provider(name: str) -> ModuleType:
    if name not in PROVIDERS:
        raise ProviderError(f"Unknown bank '{name}' (allowed: {', '.join(PROVIDERS)}).")
    return PROVIDERS[name]
