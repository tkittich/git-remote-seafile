"""The two decisions a push makes when a server refuses a pack's size (carried over from the 0.10 line, 2026-12-13; the push itself is in ``test_e2e_pack_split``)."""

from __future__ import annotations

import unittest

from git_remote_seafile.client import SeafileAPIError, SeafileConnectionError
from git_remote_seafile.diagnose import MIB, SPLIT_FLOOR_BYTES, size_refusal, split_cap_bytes

REFUSED = "Failed to upload pack-x.pack to /git-repo/objects/pack2: HTTP 413 (POST https://s) <html>Too Large"


class TestSizeRefusal(unittest.TestCase):
    def test_a_413_is_a_refusal_whatever_the_size(self):
        self.assertEqual(size_refusal(SeafileAPIError(REFUSED, http_status=413), 1), "413")

    def test_a_reset_counts_only_for_a_body_big_enough_to_be_the_limit(self):
        reset = SeafileConnectionError("Failed to upload p to /d: ConnectionError(reset) (POST https://s)")
        self.assertEqual(size_refusal(reset, 64 * MIB), "reset")
        self.assertIsNone(size_refusal(reset, 1 * MIB))

    def test_other_failures_are_not_refusals(self):
        self.assertIsNone(size_refusal(SeafileAPIError("HTTP 500 Connection pool", http_status=500), 64 * MIB))
        self.assertIsNone(size_refusal(SeafileAPIError("HTTP 403 forbidden", http_status=403), 64 * MIB))

    def test_the_cap_halves_to_whole_mib_and_stops_at_the_floor(self):
        self.assertEqual(split_cap_bytes(40 * MIB, None), 20 * MIB)
        self.assertEqual(split_cap_bytes(40 * MIB, 10 * MIB), 5 * MIB)   # a smaller cap is the base
        self.assertEqual(split_cap_bytes(40 * MIB + 5, None), 20 * MIB)
        # Half would be under the floor: the floor is tried once instead of giving up (T17)...
        self.assertEqual(split_cap_bytes(6 * MIB, None), SPLIT_FLOOR_BYTES)
        self.assertEqual(split_cap_bytes(40 * MIB, 6 * MIB), SPLIT_FLOOR_BYTES)
        # ...and a refusal at the floor (or a cap already there) ends the retries.
        self.assertIsNone(split_cap_bytes(SPLIT_FLOOR_BYTES, None))
        self.assertIsNone(split_cap_bytes(40 * MIB, SPLIT_FLOOR_BYTES))
        self.assertIsNone(split_cap_bytes(3 * MIB, None))


if __name__ == "__main__":
    unittest.main()
