"""Frequency policy tests without invoking privileged CPU controls."""

import configparser
import contextlib
import io
import unittest
from unittest.mock import patch

from auto_cpufreq import core


class FrequencyLimitTests(unittest.TestCase):
    def setUp(self):
        core._runtime_frequency_warnings.clear()
        self.addCleanup(core._runtime_frequency_warnings.clear)
        self.config = configparser.ConfigParser()
        self.config.read_string("[charger]\nscaling_max_freq = 4000000\n")
        self.frequency_state = patch.object(
            core, "get_frequency_request_state", return_value=(True, [])
        )
        for mock in (
            patch.object(core.config, "get_config", return_value=self.config),
            self.frequency_state,
            patch.object(core, "getoutput", side_effect=self.limits),
            patch.object(core, "run"),
        ):
            mock.start()
            self.addCleanup(mock.stop)
        self.maximum = 3000000

    def limits(self, command):
        return str(self.maximum if "--frequency-max-limit" in command else 400000)

    def test_temporary_ceiling_recovers_without_repeated_warning(self):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            core.set_frequencies("charger")
            core.set_frequencies("charger")
            self.maximum = 4800000
            core.set_frequencies("charger")
            self.maximum = 3000000
            core.set_frequencies("charger")
        self.assertEqual(output.getvalue().count("clamping for now"), 2)
        self.assertEqual(self.config["charger"]["scaling_max_freq"], "4000000")
        state = self.frequency_state.target.get_frequency_request_state
        requested_maxima = [
            call.args[1] for call in state.call_args_list
            if call.args[0] == "scaling_max_freq"
        ]
        self.assertEqual(requested_maxima, [3000000, 3000000, 4000000, 3000000])

    def test_invalid_non_numeric_value_still_fails(self):
        self.config["charger"]["scaling_max_freq"] = "invalid"
        with contextlib.redirect_stdout(io.StringIO()), self.assertRaises(SystemExit):
            core.set_frequencies("charger")
