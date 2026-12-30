"""The vendored definition package and Core schema are the specification's, byte for byte, when a checkout sits
three folders up, next to this repository (`python -m ocp_sdk.sync`)."""

from __future__ import annotations

from pathlib import Path

import pytest
from ocp_sdk import sync

ROOT = Path(__file__).resolve().parents[1]
SPEC = ROOT.parents[2] / "optimizationcontextprotocol"
FOLDER = ROOT / "ocp_server_inventory_replenishment" / "inventory.replenishment"


@pytest.mark.skipif(not (SPEC / "problems").is_dir(), reason="no specification checkout next to this repository")
@pytest.mark.parametrize("version", ["0.2.0", "0.3.0"])
def test_the_package_matches_the_specification(version):
    assert sync.differences(SPEC, f"inventory.replenishment@{version}", FOLDER) == []
