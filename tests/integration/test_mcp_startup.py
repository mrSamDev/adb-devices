from __future__ import annotations

import logging
from pathlib import Path

import pytest

from devicefarm.automation.display import DisplayChange, DisplayGuard
from devicefarm.contracts.errors import ConfigInvalid
from devicefarm.mcp.server import create_mcp_server, restore_display_on_start
from tests.conftest import SERIALS
from tests.integration.mcp_farm import CALLERS, McpFarm

pytestmark = pytest.mark.integration

PIXEL = SERIALS["pixel_7"]


@pytest.mark.parametrize("caller", ["", "~unowned", "Bob", "bob\n", "a b", "-x"])
async def test_the_caller_must_be_a_valid_configured_name(mcp_farm: McpFarm, caller: str) -> None:
    with pytest.raises(ConfigInvalid) as raised:
        create_mcp_server(mcp_farm.services, caller, CALLERS | {caller})
    assert caller not in raised.value.message or caller == ""
    assert raised.value.details == {}


@pytest.mark.parametrize("caller", ["carol", "~unowned", "ALICE"])
async def test_a_caller_outside_the_configured_set_is_refused_without_echoing_it(
    mcp_farm: McpFarm, caller: str
) -> None:
    with pytest.raises(ConfigInvalid) as raised:
        create_mcp_server(mcp_farm.services, caller, CALLERS)
    assert caller not in str(raised.value)
    assert raised.value.details == {}


async def test_start_up_restores_display_settings_a_crashed_run_left(
    mcp_farm: McpFarm, farm_root: Path
) -> None:
    await mcp_farm.services.display.apply(PIXEL, DisplayChange(font_scale=2.0, density=600))
    assert mcp_farm.adb.phones[PIXEL].display.font_scale == 2.0
    restarted = DisplayGuard(mcp_farm.adb, farm_root / "journal")
    await restore_display_on_start(restarted)
    settings = mcp_farm.adb.phones[PIXEL].display
    assert (settings.font_scale, settings.override_density) == (1.0, None)


async def test_start_up_goes_on_when_a_phone_cannot_be_restored_and_keeps_its_journal(
    mcp_farm: McpFarm, farm_root: Path, caplog: pytest.LogCaptureFixture
) -> None:
    await mcp_farm.services.display.apply(PIXEL, DisplayChange(font_scale=2.0))
    mcp_farm.adb.phones[PIXEL].online = False
    with caplog.at_level(logging.ERROR, logger="devicefarm.mcp.server"):
        await restore_display_on_start(DisplayGuard(mcp_farm.adb, farm_root / "journal"))
    assert "display restore at start-up incomplete" in caplog.text
    mcp_farm.adb.phones[PIXEL].online = True
    await mcp_farm.services.display.restore(PIXEL)
    assert mcp_farm.adb.phones[PIXEL].display.font_scale == 1.0
