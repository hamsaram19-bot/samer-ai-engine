import unittest

from app.toobit_live_adapter import _candidate_has_pre_entry_snapshot_metadata


class LegacyStagedProfitSnapshotMetadataTests(unittest.TestCase):
    def test_complete_pre_entry_snapshot_is_eligible_for_reconciliation(self):
        self.assertTrue(_candidate_has_pre_entry_snapshot_metadata({
            "pre_entry_position_contracts": "0",
            "pre_entry_snapshot_at": "2026-12-22T18:00:00+00:00",
        }))

    def test_missing_quantity_is_not_treated_as_verified_evidence(self):
        self.assertFalse(_candidate_has_pre_entry_snapshot_metadata({
            "pre_entry_position_contracts": None,
            "pre_entry_snapshot_at": "2026-12-22T18:00:00+00:00",
        }))

    def test_missing_timestamp_is_not_treated_as_verified_evidence(self):
        self.assertFalse(_candidate_has_pre_entry_snapshot_metadata({
            "pre_entry_position_contracts": "0",
            "pre_entry_snapshot_at": "",
        }))

    def test_non_numeric_quantity_is_not_treated_as_verified_evidence(self):
        self.assertFalse(_candidate_has_pre_entry_snapshot_metadata({
            "pre_entry_position_contracts": "unknown",
            "pre_entry_snapshot_at": "2026-12-22T18:00:00+00:00",
        }))

    def test_non_finite_quantity_is_not_treated_as_verified_evidence(self):
        self.assertFalse(_candidate_has_pre_entry_snapshot_metadata({
            "pre_entry_position_contracts": "NaN",
            "pre_entry_snapshot_at": "2026-12-22T18:00:00+00:00",
        }))

    def test_negative_quantity_is_not_treated_as_verified_evidence(self):
        self.assertFalse(_candidate_has_pre_entry_snapshot_metadata({
            "pre_entry_position_contracts": "-1",
            "pre_entry_snapshot_at": "2026-12-22T18:00:00+00:00",
        }))


if __name__ == "__main__":
    unittest.main()
