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
    ledger, pending, available = _read_staged_profit_pending_safely(
        BrokenStagedProfitLedger(), "/data/samer.db"
    )

    assert isinstance(ledger, BrokenStagedProfitLedger)
    assert pending == []
    assert available is False


def test_staged_profit_pending_read_success_is_preserved():
    ledger, pending, available = _read_staged_profit_pending_safely(
        AvailableStagedProfitLedger(), "/data/samer.db"
    )

    assert isinstance(ledger, AvailableStagedProfitLedger)
    assert pending == []
    assert available is True


def test_staged_profit_ledger_initialization_failure_is_caught(monkeypatch):
    def fail_initialization(_database_path):
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(
        "app.main.SQLiteStagedProfitLedger", fail_initialization
    )

    ledger, pending, available = _read_staged_profit_pending_safely(
        None, "/data/samer.db"
    )

    assert ledger is None
    assert pending == []
    assert available is False
