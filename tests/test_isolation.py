"""The test suite's own guard rails: no network, nothing written to the home folder."""

from __future__ import annotations

from pathlib import Path

import pytest

from memecheck.common import journal
from memecheck.common.http import get_json
from tests.conftest import NetworkUsed


def test_a_connection_attempt_fails_the_test_instead_of_being_swallowed() -> None:
    # get_json catches Exception and reports "source unavailable". If the guard raised
    # an ordinary Exception, a test that reached the network would pass unnoticed.
    assert not issubclass(NetworkUsed, Exception)
    with pytest.raises(NetworkUsed):
        get_json("http://127.0.0.1:9/never")


def test_a_name_lookup_is_refused_too() -> None:
    with pytest.raises(NetworkUsed):
        get_json("https://api.dexscreener.com/latest/dex/tokens/x")


def test_the_journal_default_is_inside_the_test_folder(tmp_path: Path) -> None:
    assert tmp_path in journal._DEFAULT_PATH.parents
    assert Path.home() not in (journal._DEFAULT_PATH.parent, journal._DEFAULT_PATH.parent.parent)
    entry_id = journal.log_entry(
        venue="dex", symbol_or_addr="X", side="long", account_usd=1.0, entry_price=1.0,
        stop_price=0.5, leverage=1.0, position_notional_usd=1.0, risk_usd=0.5,
        verdict="clean", refused=False, forced=False,
    )
    assert entry_id == 1
    assert journal._DEFAULT_PATH.exists()
    assert [e.symbol_or_addr for e in journal.list_entries()] == ["X"]
