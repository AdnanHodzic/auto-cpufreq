"""Energy Performance Bias (EPB) guards against a fake sysfs tree."""

import configparser
import contextlib
import importlib
import io
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def _module(name, **attrs):
    mod = types.ModuleType(name)
    for key, value in attrs.items():
        setattr(mod, key, value)
    return mod


class EnergyPerfBiasTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.cpu_root = Path(tmp.name) / "cpu"
        (self.cpu_root / "intel_pstate").mkdir(parents=True)
        (self.cpu_root / "cpu0" / "power").mkdir(parents=True)
        (self.cpu_root / "cpu0" / "cpufreq").mkdir(parents=True)

        self.status_path = self.cpu_root / "intel_pstate" / "status"
        self.hwp_boost_path = self.cpu_root / "intel_pstate" / "hwp_dynamic_boost"
        self.epb_path = self.cpu_root / "cpu0" / "power" / "energy_perf_bias"
        self.epp_path = (
            self.cpu_root / "cpu0" / "cpufreq" / "energy_performance_preference"
        )
        self.epb_path.write_text("6\n")

        stubs = {
            "click": _module("click"),
            "distro": _module("distro", id=lambda: "ubuntu"),
            "psutil": _module("psutil", cpu_count=lambda: 1),
            "requests": _module(
                "requests",
                get=lambda *_a, **_k: None,
                exceptions=types.SimpleNamespace(),
            ),
            "auto_cpufreq.config.config": _module(
                "auto_cpufreq.config.config",
                config=types.SimpleNamespace(get_config=configparser.ConfigParser),
            ),
            "auto_cpufreq.globals": _module(
                "auto_cpufreq.globals",
                ALL_GOVERNORS=(),
                AVAILABLE_GOVERNORS=(),
                AVAILABLE_GOVERNORS_SORTED=("performance", "powersave"),
                GITHUB="https://github.com/AdnanHodzic/auto-cpufreq",
                IS_INSTALLED_WITH_AUR=False,
                IS_INSTALLED_WITH_SNAP=False,
                POWER_SUPPLY_DIR="/tmp",
                SNAP_DAEMON_CHECK=False,
            ),
            "auto_cpufreq.modules.platform_profile": _module(
                "auto_cpufreq.modules.platform_profile",
                platform_profile=None,
            ),
            "auto_cpufreq.power_helper": _module("auto_cpufreq.power_helper"),
        }

        with patch.dict(sys.modules, stubs):
            sys.modules.pop("auto_cpufreq.core", None)
            self.core = importlib.import_module("auto_cpufreq.core")

        for attr, val in (
            ("CPU_SYSFS_ROOT", self.cpu_root),
            ("INTEL_PSTATE_STATUS_PATH", self.status_path),
            ("HWP_DYNAMIC_BOOST_PATH", self.hwp_boost_path),
        ):
            patcher = patch.object(self.core, attr, val)
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_skips_epb_write_when_intel_pstate_active_with_hwp_epp(self):
        self.status_path.write_text("active\n")
        self.epp_path.write_text("balance_performance\n")
        conf = configparser.ConfigParser()

        output = io.StringIO()
        with patch.object(self.core, "run") as mock_run:
            with contextlib.redirect_stdout(output):
                self.core.set_energy_perf_bias(conf, "charger")

        mock_run.assert_not_called()
        self.assertIn(
            "Not setting EPB (superseded by EPP when intel_pstate is active)",
            output.getvalue(),
        )

    def test_skips_epb_when_intel_pstate_missing(self):
        (self.cpu_root / "intel_pstate").rmdir()
        conf = configparser.ConfigParser()

        output = io.StringIO()
        with patch.object(self.core, "run") as mock_run:
            with contextlib.redirect_stdout(output):
                self.core.set_energy_perf_bias(conf, "charger")

        mock_run.assert_not_called()
        self.assertIn("Not setting EPB (not supported by system)", output.getvalue())

    def test_writes_epb_when_intel_pstate_passive(self):
        self.status_path.write_text("passive\n")
        conf = configparser.ConfigParser()

        def fake_run(_cmd):
            self.epb_path.write_text("4\n")
            return types.SimpleNamespace(returncode=0)

        output = io.StringIO()
        with patch.object(self.core, "run", side_effect=fake_run) as mock_run:
            with contextlib.redirect_stdout(output):
                self.core.set_energy_perf_bias(conf, "charger")

        mock_run.assert_called_once_with(
            ["cpufreqctl.auto-cpufreq", "--epb", "--set=balance_performance"]
        )
        self.assertIn('Set EPB to "balance_performance"', output.getvalue())

    def test_writes_epb_on_active_intel_pstate_without_hwp_epp(self):
        self.status_path.write_text("active\n")
        conf = configparser.ConfigParser()

        def fake_run(_cmd):
            self.epb_path.write_text("8\n")
            return types.SimpleNamespace(returncode=0)

        output = io.StringIO()
        with patch.object(self.core, "run", side_effect=fake_run) as mock_run:
            with contextlib.redirect_stdout(output):
                self.core.set_energy_perf_bias(conf, "battery")

        mock_run.assert_called_once_with(
            ["cpufreqctl.auto-cpufreq", "--epb", "--set=balance_power"]
        )
        self.assertIn('Set EPB to "balance_power"', output.getvalue())


if __name__ == "__main__":
    unittest.main()
