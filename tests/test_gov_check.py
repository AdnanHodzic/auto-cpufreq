"""gov_check against a patched governor list, not real hardware."""

import sys
import unittest
from pathlib import Path
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from auto_cpufreq import core


class GovCheckTests(unittest.TestCase):
    def check(self, governors):
        with patch.object(core, "AVAILABLE_GOVERNORS", governors):
            core.gov_check()

    def test_known_governors_pass(self):
        self.check(["performance", "powersave", "schedutil"])

    def test_extra_unknown_governor_is_ignored(self):
        # Some vendor kernels offer extra governors (e.g. walt) next to
        # the usual ones. That alone must not fail the check.
        self.check(["performance", "powersave", "schedutil", "walt"])

    def test_single_known_governor_passes(self):
        self.check(["schedutil", "walt"])

    def test_only_unknown_governors_exit(self):
        with self.assertRaises(SystemExit):
            self.check(["walt"])

    def test_no_governors_exit(self):
        with self.assertRaises(SystemExit):
            self.check([])
        with self.assertRaises(SystemExit):
            self.check([""])


if __name__ == "__main__":
    unittest.main()
