from auto_cpufreq.modules import system_info


def test_cpu_driver_unavailable(monkeypatch, tmp_path):
    monkeypatch.setattr(system_info, "CPU_SYSFS_ROOT", tmp_path)
    assert system_info.read_cpu_driver() == "Unavailable"


def test_cpu_driver_from_policy_when_cpu_zero_is_offline(monkeypatch, tmp_path):
    monkeypatch.setattr(system_info, "CPU_SYSFS_ROOT", tmp_path)
    policy = tmp_path / "cpufreq/policy1"
    policy.mkdir(parents=True)
    (policy / "scaling_driver").write_text("acpi-cpufreq\n")
    assert system_info.read_cpu_driver() == "acpi-cpufreq"


def test_cpu_zero_driver(monkeypatch, tmp_path):
    monkeypatch.setattr(system_info, "CPU_SYSFS_ROOT", tmp_path)
    cpu = tmp_path / "cpu0/cpufreq"
    cpu.mkdir(parents=True)
    (cpu / "scaling_driver").write_text("intel_pstate\n")
    assert system_info.read_cpu_driver() == "intel_pstate"
