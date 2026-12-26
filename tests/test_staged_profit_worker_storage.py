import sqlite3

from app.main import _read_staged_profit_pending_safely


class BrokenStagedProfitLedger:
    def list_pending(self, limit=1):
        raise sqlite3.OperationalError("disk I/O error")


class AvailableStagedProfitLedger:
    def list_pending(self, limit=1):
        assert limit == 1
        return []


def test_staged_profit_pending_read_failure_fails_closed_without_raising():
    pending, available = _read_staged_profit_pending_safely(
        BrokenStagedProfitLedger()
    )

    assert pending == []
    assert available is False


def test_staged_profit_pending_read_success_is_preserved():
    pending, available = _read_staged_profit_pending_safely(
        AvailableStagedProfitLedger()
    )

    assert pending == []
    assert available is True
