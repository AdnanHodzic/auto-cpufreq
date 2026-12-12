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

        for patcher in (
            patch.object(core, "CPU_SYSFS_ROOT", self.root),
            patch.object(core, "INTEL_PSTATE_STATUS_PATH", self.status),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

        run_patcher = patch.object(
            core, "run", return_value=Mock(returncode=0)
        )
        self.run = run_patcher.start()
        self.addCleanup(run_patcher.stop)

        self.conf = configparser.ConfigParser()
        self.conf["charger"] = {}
        self.conf["battery"] = {}

    def set_epb(self, profile="charger"):
        output = io.StringIO()
        with redirect_stdout(output):
            core.set_energy_perf_bias(self.conf, profile)
        return output.getvalue()

    def add_hwp_epp(self):
        (self.cpufreq / "energy_performance_preference").write_text(
            "balance_performance\n"
        )

    def test_hwp_with_epp_skips_epb(self):
        self.add_hwp_epp()

        output = self.set_epb()

        self.run.assert_not_called()
        self.assertEqual(
            output.count("Not setting EPB (HWP active, superseded by EPP)"), 1
        )

    def test_intel_pstate_active_without_epp_writes_epb(self):
        output = self.set_epb()

        self.run.assert_called_once_with(
            ["cpufreqctl.auto-cpufreq", "--epb", "--set=balance_performance"]
        )
        self.assertNotIn("Not setting EPB", output)

    def test_intel_pstate_passive_writes_epb(self):
        self.status.write_text("passive\n")
        self.add_hwp_epp()

        self.set_epb()

        self.run.assert_called_once_with(
            ["cpufreqctl.auto-cpufreq", "--epb", "--set=balance_performance"]
        )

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

    def test_configured_energy_perf_bias_reaches_cpufreqctl(self):
        self.conf["battery"] = {"energy_perf_bias": "power"}

        self.set_epb("battery")

        self.run.assert_called_once_with(
            ["cpufreqctl.auto-cpufreq", "--epb", "--set=power"]
        )


if __name__ == "__main__":
    unittest.main()
