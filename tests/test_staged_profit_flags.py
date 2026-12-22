import unittest

from app.staged_profit_flags import should_run_staged_profit_executor


class StagedProfitExecutionFlagTests(unittest.TestCase):
    def test_enabled_but_unarmed_uses_read_only_audit_path(self):
        self.assertFalse(should_run_staged_profit_executor(
            enabled=True, armed=False, pending_intent=False
        ))

    def test_armed_and_enabled_runs_executor(self):
        self.assertTrue(should_run_staged_profit_executor(
            enabled=True, armed=True, pending_intent=False
        ))

    def test_armed_without_enabled_does_not_run_executor(self):
        self.assertFalse(should_run_staged_profit_executor(
            enabled=False, armed=True, pending_intent=False
        ))

    def test_pending_intent_reconciliation_runs_even_when_unarmed(self):
        self.assertTrue(should_run_staged_profit_executor(
            enabled=True, armed=False, pending_intent=True
        ))

    def test_no_flags_and_no_pending_intent_uses_read_only_path(self):
        self.assertFalse(should_run_staged_profit_executor(
            enabled=False, armed=False, pending_intent=False
        ))


if __name__ == "__main__":
    unittest.main()
