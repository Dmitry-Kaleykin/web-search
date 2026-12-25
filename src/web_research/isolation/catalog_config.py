"""Build-time validation of engine overrides against the immutable bundled SearXNG catalog."""

from __future__ import annotations

import sys
from pathlib import Path

import yaml

from ..config import Settings


def prune_unavailable_reserves(settings: dict, bundled: dict, primary: set[str]) -> list[str]:
    """Unknown overrides lack a module name and must not break SearXNG startup.

    Keep explicitly configured custom modules but never silently remove a primary engine. The
    Python router still knows the reserve names, so missing adapters appear in diagnostics.
    """
    defaults = {entry["name"] for entry in bundled["engines"]}
    overrides = settings["engines"]
    missing = [
        entry["name"]
        for entry in overrides
        if entry["name"] not in defaults and not entry.get("engine")
    ]
    if absent := primary.intersection(missing):
        raise ValueError("Pinned SearXNG lacks primary engines: " + ", ".join(sorted(absent)))
    if missing:
        settings["engines"] = [entry for entry in overrides if entry["name"] not in missing]
        engine_settings = settings["use_default_settings"]["engines"]
        engine_settings["keep_only"] = [
            name for name in engine_settings["keep_only"] if name not in missing
        ]
    return missing


def main() -> None:
    settings_path, defaults_path = map(Path, sys.argv[1:])
    settings = yaml.safe_load(settings_path.read_text())
    defaults = yaml.safe_load(defaults_path.read_text())
    primary = set(Settings().search_healthy_engines.split(","))
    if missing := prune_unavailable_reserves(settings, defaults, primary):
        print("Pinned SearXNG lacks reserve engines: " + ", ".join(missing), flush=True)
        settings_path.write_text(yaml.safe_dump(settings, sort_keys=False))


if __name__ == "__main__":
    main()
