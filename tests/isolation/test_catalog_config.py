from __future__ import annotations

from copy import deepcopy

import pytest

from web_research.isolation.catalog_config import prune_unavailable_reserves


def test_catalog_build_skips_only_unavailable_reserves_and_keeps_custom_modules():
    profile = {
        "use_default_settings": {"engines": {"keep_only": ["old", "reserve", "custom"]}},
        "engines": [
            {"name": "old", "disabled": False},
            {"name": "reserve", "disabled": False},
            {"name": "custom", "engine": "json_engine"},
        ],
        "server": {"limiter": False},
    }
    bundled = {"engines": [{"name": "old", "engine": "old"}, {"name": "unrelated"}]}
    untouched = deepcopy(profile)
    with pytest.raises(ValueError, match="lacks primary engines"):
        prune_unavailable_reserves(profile, bundled, {"old", "reserve"})
    assert profile == untouched
    assert prune_unavailable_reserves(profile, bundled, {"old"}) == ["reserve"]
    assert [entry["name"] for entry in profile["engines"]] == ["old", "custom"]
    assert profile["use_default_settings"]["engines"]["keep_only"] == ["old", "custom"]
    assert profile["server"] == untouched["server"]
