"""EPB writes against a fake sysfs tree, not real hardware."""

import configparser
import io
import shutil
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import Mock, patch


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from auto_cpufreq import core


class EnergyPerfBiasTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.intel_pstate = self.root / "intel_pstate"
        self.intel_pstate.mkdir()
        self.status = self.intel_pstate / "status"
        self.status.write_text("active\n")
        self.cpufreq = self.root / "cpu0" / "cpufreq"
        self.cpufreq.mkdir(parents=True)
        self.epb_path = self.root / "cpu0" / "power" / "energy_perf_bias"
        self.epb_path.parent.mkdir()
        self.epb_path.write_text("6\n")
        self.write_succeeds = True

        for patcher in (
            patch.object(core, "CPU_SYSFS_ROOT", self.root),
            patch.object(core, "INTEL_PSTATE_STATUS_PATH", self.status),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

        core.epb_rejected.clear()
        self.addCleanup(core.epb_rejected.clear)

        run_patcher = patch.object(core, "run", side_effect=self.apply_epb)
        self.run = run_patcher.start()
        self.addCleanup(run_patcher.stop)

        self.conf = configparser.ConfigParser()
        self.conf["charger"] = {}
        self.conf["battery"] = {}

    def apply_epb(self, command):
        """Stand in for cpufreqctl, writing the value the kernel would keep."""
        if not self.write_succeeds:
            return Mock(returncode=1)

        requested = command[-1].split("=", 1)[1]
        target = core.normalize_epb_target(requested)
        if target is not None:
            self.epb_path.write_text(target + "\n")
        return Mock(returncode=0)

    def set_epb(self, profile="charger"):
        output = io.StringIO()
        with redirect_stdout(output):
            core.set_energy_perf_bias(self.conf, profile)
        return output.getvalue()

    def add_hwp_epp(self):
        (self.cpufreq / "energy_performance_preference").write_text(
            "balance_performance\n"
        )

    def test_hwp_with_epp_still_writes_epb(self):
        self.add_hwp_epp()

        output = self.set_epb()

        self.run.assert_called_once_with(
            ["cpufreqctl.auto-cpufreq", "--epb", "--set=balance_performance"]
        )
        self.assertIn('Set EPB to "balance_performance"', output)
        self.assertEqual(self.epb_path.read_text().strip(), "4")

    def test_intel_pstate_passive_writes_epb(self):
        self.status.write_text("passive\n")
        self.add_hwp_epp()

        output = self.set_epb()

        self.run.assert_called_once_with(
            ["cpufreqctl.auto-cpufreq", "--epb", "--set=balance_performance"]
        )
        self.assertIn('Set EPB to "balance_performance"', output)

    def test_missing_intel_pstate_status_writes_epb(self):
        self.status.unlink()
        self.add_hwp_epp()

        self.set_epb()

        self.run.assert_called_once_with(
            ["cpufreqctl.auto-cpufreq", "--epb", "--set=balance_performance"]
        )

    def test_missing_intel_pstate_skips_epb(self):
        shutil.rmtree(self.intel_pstate)

        output = self.set_epb()

        self.run.assert_not_called()
        self.assertEqual(
            output.count("Not setting EPB (not supported by system)"), 1
        )

    def test_missing_energy_perf_bias_nodes_skips_epb(self):
        shutil.rmtree(self.epb_path.parent)

        output = self.set_epb()

        self.run.assert_not_called()
        self.assertEqual(
            output.count("Not setting EPB (not supported by system)"), 1
        )

    def test_already_set_skips_cpufreqctl(self):
        self.epb_path.write_text("4\n")

        output = self.set_epb()

        self.run.assert_not_called()
        self.assertIn('EPB already set to "balance_performance" (no change)', output)

    def test_configured_energy_perf_bias_reaches_cpufreqctl(self):
        self.conf["battery"] = {"energy_perf_bias": "power"}
        self.add_hwp_epp()

        output = self.set_epb("battery")

        self.run.assert_called_once_with(
            ["cpufreqctl.auto-cpufreq", "--epb", "--set=power"]
        )
        self.assertIn('Set EPB to "power"', output)
        self.assertEqual(self.epb_path.read_text().strip(), "15")

    def test_rejected_write_is_not_retried(self):
        self.write_succeeds = False

        first = self.set_epb()
        second = self.set_epb()

        self.assertEqual(self.run.call_count, 1)
        self.assertIn('Failed to set EPB to "balance_performance"', first)
        self.assertIn(
            'Not retrying EPB write to "balance_performance"', second
        )
        self.assertEqual(core.epb_rejected["charger"], "balance_performance")

    def test_changed_config_retries_after_a_rejection(self):
        self.write_succeeds = False
        self.set_epb()
        self.write_succeeds = True
        self.conf["charger"] = {"energy_perf_bias": "performance"}

        output = self.set_epb()

        self.assertEqual(self.run.call_count, 2)
        self.assertIn('Set EPB to "performance"', output)
        self.assertNotIn("charger", core.epb_rejected)


if __name__ == "__main__":
    unittest.main()
