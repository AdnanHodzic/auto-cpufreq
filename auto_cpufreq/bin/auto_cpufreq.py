#!/usr/bin/env python3
#
# auto-cpufreq - Automatic CPU speed & power optimizer for Linux
#
# Blog post: https://foolcontrol.org/?p=3124

# core import
import sys, time, os
from subprocess import run

from auto_cpufreq.battery_scripts.battery import *
from auto_cpufreq.config.config import config as conf, find_config_file
from auto_cpufreq.core import *
from auto_cpufreq.globals import GITHUB, IS_INSTALLED_WITH_AUR, IS_INSTALLED_WITH_SNAP
from auto_cpufreq.modules.platform_profile import platform_profile
from auto_cpufreq.modules.system_info import (
    format_platform_profile_summary,
    print_system_report,
)
from auto_cpufreq.modules.system_monitor import ViewType, SystemMonitor

# import everything from power_helper, including bluetooth_disable and bluetooth_enable
from auto_cpufreq.power_helper import *
from threading import Thread


@click.command()
@click.option(
    "--monitor", is_flag=True, help="Monitor and see suggestions for CPU optimizations"
)
@click.option(
    "--live", is_flag=True, help="Monitor and make (temp.) suggested CPU optimizations"
)
@click.option("--daemon", is_flag=True, hidden=True)
@click.option(
    "--install",
    is_flag=True,
    help="Install daemon for (permanent) automatic CPU optimizations",
)
@click.option(
    "--update",
    is_flag=False,
    help="Update daemon and package for (permanent) automatic CPU optimizations",
    flag_value="--update",
)
@click.option(
    "--remove",
    is_flag=True,
    help="Remove daemon for (permanent) automatic CPU optimizations",
)
@click.option(
    "--force",
    is_flag=False,
    help='Force use of either "powersave" or "performance" governors. Setting to "reset" will go back to normal mode',
)
@click.option(
    "--turbo",
    is_flag=False,
    help='Force use of CPU turbo mode, if supported, with "never" or "always". Setting to "auto" automatically handles turbo mode',
)
@click.option(
    "--config",
    is_flag=False,
    required=False,
    help="Use config file at defined path",
)
@click.option(
    "--stats", is_flag=True, help="View live stats of CPU optimizations made by daemon"
)
@click.option("--pp", is_flag=True, help="Show Platform Profile information")
@click.option("--get-state", is_flag=True, hidden=True)
@click.option("--bluetooth_boot_off", is_flag=True, help="Turn off Bluetooth on boot")
@click.option("--bluetooth_boot_on", is_flag=True, help="Turn on Bluetooth on boot")
@click.option(
    "--diagnostic-log",
    is_flag=True,
    help="Record opt-in session diagnostics for --stats, --monitor or --live",
)
@click.option(
    "--debug", is_flag=True, help="Show debug info (include when submitting bugs)"
)
@click.option("--version", is_flag=True, help="Show currently installed version")
@click.option("--donate", is_flag=True, help="Support the project")
def main(
    monitor,
    live,
    daemon,
    install,
    update,
    remove,
    force,
    turbo,
    config,
    stats,
    pp,
    get_state,
    bluetooth_boot_off,
    bluetooth_boot_on,
    diagnostic_log,
    debug,
    version,
    donate,
):
    interactive_modes = sum(bool(value) for value in (stats, monitor, live))
    if debug and interactive_modes:
        raise click.UsageError(
            "--debug is a separate one-shot command; run it independently "
            "of --stats, --monitor or --live"
        )
    if diagnostic_log:
        if interactive_modes != 1:
            raise click.UsageError(
                "--diagnostic-log requires --stats, --monitor or --live "
                "(choose exactly one)"
            )
        if (
            daemon
            or install
            or update is not None
            or remove
            or force is not None
            or turbo is not None
            or pp
            or get_state
            or bluetooth_boot_off
            or bluetooth_boot_on
            or version
            or donate
        ):
            raise click.UsageError(
                "--diagnostic-log cannot be combined with management, "
                "override or noninteractive options"
            )

    # display info if config file is used
    config_path = find_config_file(config)
    conf.set_path(config_path)

    def config_info_dialog():
        if conf.has_config():
            print("\nUsing settings defined in " + config_path + " file")

    if len(sys.argv) == 1:
        print("\n" + "-" * 32 + " auto-cpufreq " + "-" * 33 + "\n")
        print("Automatic CPU speed & power optimizer for Linux")

        print("\nExample usage:\nauto-cpufreq --monitor")
        print("\n-----\n")

        run(["auto-cpufreq", "--help"])
        footer()
    else:
        # set governor override unless None or invalid
        if force is not None:
            not_running_daemon_check()
            root_check()  # Calling root_check before set_override as it will require sudo access
            set_override(force)  # Calling set override, only if force has some values

        if turbo is not None:
            not_running_daemon_check()
            root_check()
            set_turbo_override(turbo)

        if monitor:
            if IS_INSTALLED_WITH_SNAP:
                daemon_running_msg()
                sys.exit(0)
            running_daemon_check()
            root_check()
            conf.notifier.start()
            if IS_INSTALLED_WITH_SNAP:
                gnome_power_detect_snap()
                tlp_service_detect_snap()
            else:
                gnome_power_detect()
                tlp_service_detect()

            if (
                IS_INSTALLED_WITH_SNAP
                or tlp_stat_exists
                or (systemctl_exists and not bool(gnome_power_status))
            ):
                try:
                    input("press Enter to continue or Ctrl + c to exit...")
                except KeyboardInterrupt:
                    conf.stop_watching()
                    sys.exit(0)

            monitor = SystemMonitor(
                suggestion=True, type=ViewType.MONITOR, diagnostic_log=diagnostic_log
            )
            monitor.run(on_quit=conf.stop_watching)
        elif live:
            if IS_INSTALLED_WITH_SNAP:
                daemon_running_msg()
                sys.exit(0)
            running_daemon_check()
            root_check()
            start_battery_daemon()
            conf.notifier.start()
            if IS_INSTALLED_WITH_SNAP:
                gnome_power_detect_snap()
                tlp_service_detect_snap()
            else:
                gnome_power_detect_live()
                tuned_stop_live()
                tlp_service_detect()

            if (
                IS_INSTALLED_WITH_SNAP
                or tlp_stat_exists
                or (systemctl_exists and not bool(gnome_power_status))
            ):
                try:
                    input("press Enter to continue or Ctrl + c to exit...")
                except KeyboardInterrupt:
                    conf.stop_watching()
                    sys.exit(0)

            gnome_power_stop_live()
            cpufreqctl()

            def live_daemon():
                # Redirect stdout to suppress prints
                class NullWriter:
                    def write(self, _):
                        pass

                    def flush(self):
                        pass

                try:
                    sys.stdout = NullWriter()

                    while True:
                        time.sleep(1)
                        set_autofreq()
                except KeyboardInterrupt:
                    raise
                except Exception:
                    pass

            def live_daemon_off():
                gnome_power_start_live()
                tuned_start_live()
                cpufreqctl_restore()
                conf.stop_watching()

            thread = Thread(target=live_daemon, daemon=True)
            thread.start()

            monitor = SystemMonitor(type=ViewType.LIVE, diagnostic_log=diagnostic_log)
            monitor.run(on_quit=live_daemon_off)
        elif daemon:
            config_info_dialog()
            root_check()
            file_stats()
            if IS_INSTALLED_WITH_SNAP and SNAP_DAEMON_CHECK == "enabled":
                gnome_power_detect_snap()
                tlp_service_detect_snap()
            elif not IS_INSTALLED_WITH_SNAP:
                gnome_power_detect()
                tlp_service_detect()
            start_battery_daemon()
            conf.notifier.start()
            while True:
                try:
                    footer()
                    gov_check()
                    cpufreqctl()
                    print_system_report()
                    set_autofreq()
                    countdown(2)
                except KeyboardInterrupt:
                    break
            conf.stop_watching()
        elif install:
            if IS_INSTALLED_WITH_SNAP:
                daemon_running_msg()
                sys.exit(0)
            root_check()
            running_daemon_check()
            gov_check()
            if deploy_daemon() != 0:
                print("Failed to install the auto-cpufreq daemon.")
                sys.exit(1)
            deploy_complete_msg()
        elif update:
            root_check()
            custom_dir = "/opt/auto-cpufreq/source"
            for arg in sys.argv:
                if arg.startswith("--update="):
                    custom_dir = arg.split("=")[1]
                    sys.argv.remove(arg)

            if "--update" in sys.argv:
                update = True
                sys.argv.remove("--update")
                if len(sys.argv) == 2:
                    custom_dir = sys.argv[1]

            if IS_INSTALLED_WITH_SNAP:
                print("Detected auto-cpufreq was installed using snap")
                # refresh snap directly using this command
                # path wont work in this case

                print(
                    "Please update using snap package manager, i.e: `sudo snap refresh auto-cpufreq`."
                )
                # check for AUR
            elif IS_INSTALLED_WITH_AUR:
                print(
                    "Arch-based distribution with AUR support detected. Please refresh auto-cpufreq using your AUR helper."
                )
            else:
                target_tag = check_for_update()
                if target_tag is None:
                    sys.exit(1)
                if target_tag is False:
                    return
                ans = (
                    input(
                        "Do you want to update auto-cpufreq to the latest release? [Y/n]: "
                    )
                    .strip()
                    .lower()
                )
                if ans in ["", "y", "yes"]:
                    os.makedirs(custom_dir, exist_ok=True)
                    daemon_was_installed = os.path.exists(
                        "/usr/local/bin/auto-cpufreq-remove"
                    )
                    if daemon_was_installed:
                        if remove_daemon() != 0:
                            print(
                                "The existing auto-cpufreq daemon could not be removed; update aborted."
                            )
                            sys.exit(1)
                        remove_complete_msg()
                    if not new_update(custom_dir, target_tag):
                        if daemon_was_installed:
                            print(
                                "Update failed. Reinstalling the daemon from the active source generation."
                            )
                            daemon_restore = run(
                                ["/usr/local/bin/auto-cpufreq", "--install"]
                            )
                            if daemon_restore.returncode != 0:
                                print(
                                    "The daemon could not be restored automatically; run `sudo auto-cpufreq --install` after resolving the reported error."
                                )
                        sys.exit(1)
                    if daemon_was_installed:
                        print("enabling daemon")
                        daemon_install = run(
                            ["/usr/local/bin/auto-cpufreq", "--install"]
                        )
                        if daemon_install.returncode != 0:
                            print(
                                "The source release was updated, but the daemon could not be installed."
                            )
                            sys.exit(1)
                    version_result = run(
                        ["/usr/local/bin/auto-cpufreq", "--version"],
                        capture_output=True,
                        text=True,
                    )
                    installed_version = parse_version_output(version_result.stdout)
                    if (
                        version_result.returncode != 0
                        or installed_version is None
                        or installed_version != target_tag.removeprefix("v")
                    ):
                        print(
                            "The updated auto-cpufreq command did not report the selected release."
                        )
                        sys.exit(1)
                    print(
                        f"auto-cpufreq is installed with the latest release ({target_tag})"
                    )
                else:
                    print("Aborted")
        elif remove:
            root_check()
            if IS_INSTALLED_WITH_SNAP:
                run("snapctl set daemon=disabled", shell=True)
                run("snapctl stop --disable auto-cpufreq", shell=True)
                if auto_cpufreq_stats_path.exists():
                    if auto_cpufreq_stats_file is not None:
                        auto_cpufreq_stats_file.close()

                    auto_cpufreq_stats_path.unlink()
                # ToDo:
                # {the following snippet also used in --update, update it there too(if required)}
                # * undo bluetooth boot disable
                gnome_power_rm_reminder_snap()
            elif remove_daemon() != 0:
                print("Failed to remove the auto-cpufreq daemon.")
                sys.exit(1)
            remove_complete_msg()
        elif stats:
            not_running_daemon_check()
            config_info_dialog()
            if IS_INSTALLED_WITH_SNAP:
                gnome_power_detect_snap()
                tlp_service_detect_snap()
            else:
                gnome_power_detect()
                tlp_service_detect()

            if (
                IS_INSTALLED_WITH_SNAP
                or tlp_stat_exists
                or (systemctl_exists and not bool(gnome_power_status))
            ):
                try:
                    input("press Enter to continue or Ctrl + c to exit...")
                except KeyboardInterrupt:
                    conf.stop_watching()
                    sys.exit(0)

            monitor = SystemMonitor(type=ViewType.STATS, diagnostic_log=diagnostic_log)
            monitor.run()
        elif pp:
            print("Platform Profile")
            for line in format_platform_profile_summary(platform_profile.snapshot()):
                print(line)
        elif get_state:
            not_running_daemon_check()
            override = get_override()
            print(override)
        elif bluetooth_boot_off:
            if IS_INSTALLED_WITH_SNAP:
                footer()
                bluetooth_notif_snap()
                footer()
            else:
                footer()
                root_check()
                bluetooth_disable()
                footer()
        elif bluetooth_boot_on:
            if IS_INSTALLED_WITH_SNAP:
                footer()
                bluetooth_on_notif_snap()
                footer()
            else:
                footer()
                root_check()
                bluetooth_enable()
                footer()
        elif debug:
            # ToDo: add status of GNOME Power Profile service status
            config_info_dialog()
            root_check()
            battery_get_thresholds()
            cpufreqctl()
            footer()
            print_system_report()
            print()
            app_version()
            print()
            python_info()
            print()
            device_info()
            print(f"Battery is: {'' if charging() else 'dis'}charging")
            print()
            app_res_use()
            get_load()
            get_current_gov()
            get_turbo()
            hwp_dynamic_boost = get_hwp_dynamic_boost()
            if hwp_dynamic_boost is not None:
                print(f"HWP Dynamic Boost: {'On' if hwp_dynamic_boost else 'Off'}")
            footer()
        elif version:
            footer()
            distro_info()
            app_version()
            footer()
        elif donate:
            footer()
            print("If auto-cpufreq helped you out and you find it useful ...\n")
            print("Show your appreciation by donating!")
            print(GITHUB + "#donate")
            footer()


if __name__ == "__main__":
    main()
