#!/usr/bin/env python3
#
# auto-cpufreq - core functionality
import click, distro, os, platform, psutil, sys
from importlib.metadata import metadata, PackageNotFoundError
from fcntl import flock, LOCK_EX, LOCK_NB
from stat import S_ISDIR, S_ISREG
from math import isclose
from pathlib import Path
from pickle import dump, load
from shutil import copy
from subprocess import call, DEVNULL, getoutput, run, TimeoutExpired
from tempfile import mkstemp
from time import sleep
from warnings import filterwarnings

from auto_cpufreq.config.config import config
from auto_cpufreq.globals import (
    ALL_GOVERNORS, AVAILABLE_GOVERNORS, AVAILABLE_GOVERNORS_SORTED, GITHUB, IS_INSTALLED_WITH_AUR, IS_INSTALLED_WITH_SNAP, POWER_SUPPLY_DIR, SNAP_DAEMON_CHECK
)
from auto_cpufreq.modules.platform_profile import platform_profile
from auto_cpufreq.power_helper import *

filterwarnings("ignore")

# add path to auto-cpufreq executables for GUI
if "PATH" in os.environ:
    os.environ["PATH"] += os.pathsep + "/usr/local/bin"
else:
    os.environ["PATH"] = "/usr/local/bin"

# ToDo:
# - replace get system/CPU load from: psutil.getloadavg() | available in 5.6.2)

SOURCE_INSTALL_ROOT = Path("/opt/auto-cpufreq")
SOURCE_PACKAGE_FILE = Path(__file__).resolve()
SOURCE_INSTALL_SCRIPTS_DIR = SOURCE_INSTALL_ROOT / "current/share/scripts"
SCRIPTS_DIR = SOURCE_INSTALL_SCRIPTS_DIR if SOURCE_INSTALL_SCRIPTS_DIR.is_dir() else Path("/usr/local/share/auto-cpufreq/scripts/")
CPUS = os.cpu_count()



# Note:
# "load1m" & "cpuload" can't be global vars and to in order to show correct data must be
# decraled where their execution takes place

# powersave/performance system load thresholds
performance_load_threshold = (50 * CPUS) / 100
powersave_load_threshold = (75 * CPUS) / 100

# auto-cpufreq stats file path
auto_cpufreq_stats_file = None
auto_cpufreq_stats_path = None

# track governor override and turbo boost override
if IS_INSTALLED_WITH_SNAP:
    auto_cpufreq_stats_path = Path("/var/snap/auto-cpufreq/current/auto-cpufreq.stats")
    governor_override_state = Path("/var/snap/auto-cpufreq/current/override.pickle")
    turbo_override_state    = Path("/var/snap/auto-cpufreq/current/turbo-override.pickle")
else:
    auto_cpufreq_stats_path = Path("/var/run/auto-cpufreq.stats")
    governor_override_state = Path("/opt/auto-cpufreq/override.pickle")
    turbo_override_state    = Path("/opt/auto-cpufreq/turbo-override.pickle")

last_applied_config_section = None

def file_stats():
    global auto_cpufreq_stats_file
    auto_cpufreq_stats_file = open(auto_cpufreq_stats_path, "w")
    sys.stdout = auto_cpufreq_stats_file

def get_override():
    if os.path.isfile(governor_override_state):
        with open(governor_override_state, "rb") as store: return load(store)
    else: return "default"

def set_override(override):
    if override in ["powersave", "performance"]:
        with open(governor_override_state, "wb") as store:
            dump(override, store)
        print(f"Set governor override to {override}")
    elif override == "reset":
        if os.path.isfile(governor_override_state):
            os.remove(governor_override_state)
        print("Governor override removed")
    elif override is not None: print("Invalid option.\nUse force=performance, force=powersave, or force=reset")

def get_turbo_override():
    if os.path.isfile(turbo_override_state):
        with open(turbo_override_state, "rb") as store: return load(store)
    else: return "auto"

def set_turbo_override(override):
    if override in ["never", "always"]:
        with open(turbo_override_state, "wb") as store:
            dump(override, store)
        print(f"Set turbo boost override to {override}")
    elif override == "auto":
        if os.path.isfile(turbo_override_state):
            os.remove(turbo_override_state)
        print("Turbo override removed")
    elif override is not None: print("Invalid option.\nUse turbo=always, turbo=never, or turbo=auto")

# get distro name
try: dist_name = distro.id()
except PermissionError:
    # Current work-around for Pop!_OS where symlink causes permission issues
    print("[!] Warning: Cannot get distro name")
    if IS_INSTALLED_WITH_SNAP and os.path.exists("/etc/pop-os/os-release"):
        print("[!] Snap install on PopOS detected, you must manually run the following"
                " commands in another terminal:\n")
        print("[!] Backup the /etc/os-release file:")
        print("sudo mv /etc/os-release /etc/os-release-backup\n")
        print("[!] Create hardlink to /etc/os-release:")
        print("sudo ln /etc/pop-os/os-release /etc/os-release\n")
        print("[!] Aborting. Restart auto-cpufreq when you created the hardlink")
    else:
        print("[!] Check /etc/os-release permissions and make sure it is not a symbolic link")
        print("[!] Aborting...")
    sys.exit(1)

# display running version of auto-cpufreq
def app_version():
    print("auto-cpufreq version: ", end="")

    if IS_INSTALLED_WITH_SNAP: print(getoutput(r"echo \(Snap\) $SNAP_VERSION"))
    elif IS_INSTALLED_WITH_AUR: print(getoutput("pacman -Qi auto-cpufreq | grep Version"))
    else:
        try: print(get_formatted_version())
        except Exception as e: print(repr(e))

def is_source_installation():
    package_file = SOURCE_PACKAGE_FILE
    # Identify even an old generation whose current link changed while this
    # process was starting; it must never fall through to native deployment.
    if package_file.is_relative_to(SOURCE_INSTALL_ROOT / "venv"):
        return True
    releases = SOURCE_INSTALL_ROOT / "releases"
    if not package_file.is_relative_to(releases):
        return False
    relative = package_file.relative_to(releases).parts
    return len(relative) > 2 and relative[1] == "venv"

def run_source_updater(*args, privileged=False, **kwargs):
    # The CLI/GUI can also be invoked through their venv entry points. Use
    # the same stable helper as the wrapper, without invoking an older wrapper
    # that might have survived an interrupted migration.
    updater = SOURCE_INSTALL_ROOT / "source-update.py"
    for path, kind in ((SOURCE_INSTALL_ROOT.parent, S_ISDIR), (SOURCE_INSTALL_ROOT, S_ISDIR), (updater, S_ISREG)):
        info = path.lstat()
        mask = 0o002 if path == SOURCE_INSTALL_ROOT.parent and info.st_gid == 0 else 0o022
        if not kind(info.st_mode) or info.st_uid != 0 or info.st_mode & mask:
            raise PermissionError(f"Unsafe source updater path: {path}")
    python = sys.executable
    if privileged:
        # Recovery must not depend on either the public wrapper or the venv.
        # Prefer the distro default, then other versioned distro interpreters.
        # Never select a Python executable from the invoking user's PATH.
        versioned = sorted(
            (p for p in Path("/usr/bin").glob("python3.*") if p.name[8:].isascii() and p.name[8:].isdigit()),
            key=lambda p: int(p.name[8:]), reverse=True,
        )
        for candidate in (Path("/usr/bin/python3"), *versioned):
            python = str(candidate)
            try:
                probe = run([python, "-I", "-S", "-c",
                             "import sys; sys.exit(not ((3, 9) <= sys.version_info[:2] < (4, 0)))"],
                            capture_output=True, timeout=15)
            except (OSError, TimeoutExpired):
                continue
            if probe.returncode == 0:
                break
        else:
            raise OSError("Python >= 3.9 and < 4.0 is required by the source updater.")
    command = [python, "-I", "-S", str(updater), *args]
    return run((["pkexec"] if privileged else []) + command, **kwargs)


def check_for_update():
    # Return the exact published tag, False when current, or None on failure.
    # The GTK worker performs only the helper's read-only version check.
    if not is_source_installation():
        print("The built-in updater is available only for auto-cpufreq source installations.")
        print("Update this installation through the package manager that provided it.")
        return None
    try:
        result = run_source_updater("--check", capture_output=True, text=True)
    except OSError as error:
        print(f"Source update check failed: {error}")
        return None
    if result.returncode != 0:
        print(result.stderr)
        return None
    return result.stdout.strip() or False


def get_literal_version(package_name):
    try:
        return metadata(package_name)["Version"]
    except PackageNotFoundError:
        return f"Package '{package_name}' not found"

# return formatted version for a better readability
def get_formatted_version():
    literal_version = get_literal_version("auto-cpufreq")
    release, separator, revision = literal_version.partition("+")
    if separator and revision:
        return f"{release} (git: {revision})"
    return release

def app_res_use():
    p = psutil.Process()
    print("auto-cpufreq system resource consumption:")
    print("cpu usage:", p.cpu_percent(), "%")
    print("memory use:", round(p.memory_percent(), 2), "%")

# set/change state of turbo
def turbo(value: bool = None):
    """
    Get and set turbo mode
    """
    p_state = Path("/sys/devices/system/cpu/intel_pstate/no_turbo")
    cpufreq = Path("/sys/devices/system/cpu/cpufreq/boost")
    amd_pstate = Path("/sys/devices/system/cpu/amd_pstate/status")

    if p_state.exists():
        inverse = True
        f = p_state
    elif cpufreq.exists():
        f = cpufreq
        inverse = False
    elif amd_pstate.exists():
        amd_value = amd_pstate.read_text().strip()
        if amd_value == "active":
            print("CPU turbo is controlled by amd-pstate-epp driver")
        # Basically, no other value should exist.
        return False
    else:
        print("Warning: CPU turbo is not available")
        return False
    
    if value is not None:
        turbo_override = get_turbo_override()
        if turbo_override != "auto":
            # Set the value in respect to if turbo override is enabled or not.
            if turbo_override == "always":
                value = True
            elif turbo_override == "never":
                value = False

        try: f.write_text(f"{int(value ^ inverse)}\n")
        except PermissionError:
            print("Warning: Changing CPU turbo is not supported. Skipping.")
            return False

    return bool(int(f.read_text().strip())) ^ inverse

def get_turbo(): print("Currently turbo boost is:", "on" if turbo() else "off")
def set_turbo(value:bool):
    print("Setting turbo boost:", "on" if value else "off")
    turbo(value)


# ignore these devices under /sys/class/power_supply/
def get_power_supply_ignore_list():

    conf = config.get_config()

    list = []

    if conf.has_section("power_supply_ignore_list"):
        for i in conf["power_supply_ignore_list"]:
            list.append(conf["power_supply_ignore_list"][i])

    # these are hard coded power supplies that will always be ignored
    list.append("hidpp_battery")
    return list


def charging():
    """Return whether the system should use the charger profile."""
    from auto_cpufreq.modules.system_info import SystemInfo

    is_ac_plugged = SystemInfo.external_power_state()
    return is_ac_plugged is not False

def get_current_gov():
    return print(
        "Currently using:",
        getoutput("cpufreqctl.auto-cpufreq --governor").strip().split(" ")[0],
        "governor",
    )

def cpufreqctl():
    """
    deploy cpufreqctl.auto-cpufreq script
    """
    if not (IS_INSTALLED_WITH_SNAP or os.path.isfile("/usr/local/bin/cpufreqctl.auto-cpufreq")):
        copy(SCRIPTS_DIR / "cpufreqctl.sh", "/usr/local/bin/cpufreqctl.auto-cpufreq")
        call(["chmod", "a+x", "/usr/local/bin/cpufreqctl.auto-cpufreq"])

def cpufreqctl_restore():
    """
    remove cpufreqctl.auto-cpufreq script
    """
    if not IS_INSTALLED_WITH_SNAP and os.path.isfile("/usr/local/bin/cpufreqctl.auto-cpufreq"):
        os.remove("/usr/local/bin/cpufreqctl.auto-cpufreq")

def footer(l=79): print("\n" + "-" * l + "\n")

def deploy_complete_msg():
    print("\n" + "-" * 17 + " auto-cpufreq daemon installed and running " + "-" * 17 + "\n")
    print("To view live stats, run:\nauto-cpufreq --stats")
    print("\nauto-cpufreq makes all decisions automatically, if you would like to")
    print("configure certain setting to your own liking, please refer to:\nhttps://github.com/AdnanHodzic/auto-cpufreq#configuring-auto-cpufreq")
    print("\nTo disable and remove auto-cpufreq daemon, run:\nsudo auto-cpufreq --remove")
    footer()

def remove_complete_msg():
    print("\n" + "-" * 25 + " auto-cpufreq daemon removed " + "-" * 25 + "\n")
    print("auto-cpufreq daemon successfully removed.")
    footer()

def _source_script(name, *args):
    return call(["bash", str(SCRIPTS_DIR / name), *args])


def source_live_is_running():
    # Legacy versions do not take the lock. Recognize their source entry point,
    # not arbitrary command lines containing auto-cpufreq or --live.
    for process in psutil.process_iter():
        if process.pid == os.getpid():
            continue
        try:
            args = process.cmdline()
        except (psutil.AccessDenied, psutil.NoSuchProcess, psutil.ZombieProcess, OSError):
            continue
        if "--live" not in args:
            continue
        command = Path(args[0])
        if command.name != "auto-cpufreq" and not command.name.startswith("python"):
            continue
        for directory in ("venv/bin", "current/venv/bin", "releases/*/venv/bin"):
            if command.parent.match(str(SOURCE_INSTALL_ROOT / directory)) \
                and str(command.parent / "auto-cpufreq") in args:
                return True
    return False


def acquire_source_operation_lock():
    # Bash and Python must lock the same directory inode.
    lock_dir = Path("/run/auto-cpufreq")
    fd = None
    try:
        lock_dir.mkdir(mode=0o755, exist_ok=True)
        lock_stat = lock_dir.lstat()
        if not S_ISDIR(lock_stat.st_mode) or lock_stat.st_uid != 0 or lock_stat.st_mode & 0o022:
            raise PermissionError("unsafe source installer lock directory")

        inherited = os.environ.pop("AUTO_CPUFREQ_LOCK_FD", None)
        if inherited is None:
            fd = os.open(lock_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        else:
            if (not inherited.isascii() or not inherited.isdecimal()
                or len(inherited) > 10 or not 3 <= int(inherited) < 2**31):
                raise PermissionError("invalid inherited source installer lock descriptor")
            candidate = int(inherited)
            if not os.path.samestat(os.fstat(candidate), lock_stat):
                raise PermissionError("inherited descriptor is not the source installer lock")
            fd = candidate
            os.set_inheritable(fd, False)
        if not os.path.samestat(os.fstat(fd), lock_stat):
            raise PermissionError("source installer lock directory changed")
        flock(fd, LOCK_EX | LOCK_NB)

        root_stat = SOURCE_INSTALL_ROOT.lstat()
        if not S_ISDIR(root_stat.st_mode) or root_stat.st_uid != 0 or root_stat.st_mode & 0o022:
            raise PermissionError("unsafe source installation directory")
        active_venv = SOURCE_INSTALL_ROOT / "current/venv"
        if not active_venv.is_dir():
            active_venv = SOURCE_INSTALL_ROOT / "venv"
        if not SOURCE_PACKAGE_FILE.is_relative_to(active_venv.resolve(strict=True)):
            raise RuntimeError("the source generation changed; retry using auto-cpufreq")
        if source_live_is_running():
            raise RuntimeError("source auto-cpufreq --live is running; stop it and retry")
        return fd
    except BaseException:
        if fd is not None:
            os.close(fd)
        raise


def _source_daemon_operation(install):
    fd = None
    try:
        fd = acquire_source_operation_lock()
        return _change_source_daemon(install)
    except (OSError, RuntimeError) as error:
        print(f"Error: source daemon operation failed: {error}")
        return 1
    finally:
        if fd is not None:
            os.close(fd)


def _change_source_daemon(install, *, state="enabled-active", preserve_runtime=False,
                          scripts_dir=None, template_share=None, disable_power=True):
    # The installer already holds the source lock. It can use the verified
    # candidate's management scripts for an older generation's templates
    # during rollback, without importing the older generation's code.
    source_script = _source_script
    template_scripts = SCRIPTS_DIR
    share_args = ()
    state_args = ()
    if scripts_dir is not None:
        management_scripts = Path(scripts_dir)

        def source_script(name, *args):
            return call(["bash", str(management_scripts / name), *args])
    if template_share is not None:
        template_scripts = Path(template_share) / "scripts"
        share_args = ("--share-dir", str(template_share))
    daemon_states = ("enabled-active", "enabled-inactive", "disabled-active", "disabled-inactive")
    if state not in daemon_states or (not disable_power and not preserve_runtime):
        raise ValueError("invalid source daemon state")
    if preserve_runtime or state != "enabled-active":
        state_args = ("--state", state)

    intent = SOURCE_INSTALL_ROOT / ".daemon-intent"
    try:
        intent_stat = intent.lstat()
    except FileNotFoundError:
        has_intent = False
    else:
        if (not S_ISREG(intent_stat.st_mode) or intent_stat.st_uid != 0
            or intent_stat.st_mode & 0o7777 != 0o600
            or intent.read_bytes() not in tuple(f"{name}\n".encode() for name in (*daemon_states, "absent"))):
            print(f"Error: refusing to modify an unexpected daemon state file: {intent}")
            return 1
        has_intent = True

    def record_intent(desired):
        # Persist the requested state before mutations, including an explicit
        # removal overriding an unfinished installation or migration.
        fd, temporary = mkstemp(prefix=".daemon-intent.", dir=intent.parent)
        try:
            with os.fdopen(fd, "w") as stream:
                stream.write(f"{desired}\n")
            os.replace(temporary, intent)
        finally:
            Path(temporary).unlink(missing_ok=True)

    if not install and has_intent:
        record_intent("absent")

    # Validate the daemon scripts before touching power services or runtime files.
    helpers = {
        Path("/usr/local/bin/auto-cpufreq-remove"): template_scripts / "auto-cpufreq-remove.sh",
        Path("/usr/local/bin/auto-cpufreq-install"): template_scripts / "auto-cpufreq-install.sh",
        Path("/usr/local/bin/cpufreqctl.auto-cpufreq"): template_scripts / "cpufreqctl.sh",
    }
    marker = Path("/usr/local/bin/auto-cpufreq-remove")
    for path, template in helpers.items():
        if path.is_symlink() or (path.exists() and (
            not path.is_file() or path.stat().st_uid != 0 or path.read_bytes() != template.read_bytes()
        )):
            print(f"Error: refusing to modify an unmanaged helper: {path}")
            return 1

    status = source_script("auto-cpufreq-remove.sh", "--source", "--check")
    if status not in (0, 10):
        return status
    power_state = SOURCE_INSTALL_ROOT / ".power-state"
    has_power_state = power_state.exists() or power_state.is_symlink()
    preserve_power = install and preserve_runtime and has_power_state and disable_power
    pending = marker.exists() or (has_power_state and not preserve_power) or status == 10
    runtime_paths = (governor_override_state, auto_cpufreq_stats_path)
    previous_helpers = {}
    previous_runtime = set()
    previous_stats = None

    if install:
        if pending or (has_intent and not preserve_runtime):
            print("Error: an existing or unfinished daemon installation was found. Run 'sudo auto-cpufreq --remove' first.")
            return 1
        if source_script("auto-cpufreq-install.sh", "--source", "--check", *share_args):
            return 1
        for path in (auto_cpufreq_stats_path, governor_override_state, turbo_override_state):
            if path.is_symlink() or (path.exists() and not S_ISREG(path.stat().st_mode)):
                print(f"Error: refusing to use an unexpected runtime path: {path}")
                return 1
        previous_helpers = {path: path.stat().st_mode & 0o7777 for path in helpers if path.exists()}
        previous_runtime = {path for path in runtime_paths if path.exists()}
        if auto_cpufreq_stats_path in previous_runtime:
            # A daemon that fails during startup may already have truncated the old log.
            previous_stats = auto_cpufreq_stats_path.read_bytes()
        # The outer installer owns migration intent until publication commits.
        # Standalone deployment must record its own goal before any mutation.
        if not preserve_runtime:
            record_intent(state)
        # Publish the removal marker first so interruption is recoverable.
        for path, template in helpers.items():
            if path in previous_helpers:
                if previous_helpers[path] != 0o755:
                    path.chmod(0o755)
                continue
            fd, temporary = mkstemp(prefix=f".{path.name}.", dir=path.parent)
            try:
                with os.fdopen(fd, "wb") as stream:
                    stream.write(template.read_bytes())
                    os.fchmod(stream.fileno(), 0o755)
                os.replace(temporary, path)
            finally:
                Path(temporary).unlink(missing_ok=True)
        tlp_service_detect()
        # Preserve the host settings during migration or rollback, even when
        # the old deployment did not have a power-state journal.
        power_args = ("--preserve",) if preserve_runtime else ()
        if not disable_power or not source_script("auto-cpufreq-power-state.sh", "disable", *power_args):
            if not source_script("auto-cpufreq-install.sh", "--source", *state_args, *share_args):
                if not preserve_runtime:
                    intent.unlink()
                return 0
        print("Error: daemon deployment failed; attempting cleanup.")
    elif not pending:
        intent.unlink(missing_ok=True)
        print("auto-cpufreq daemon is already removed.")
        return 0
    elif not has_intent:
        record_intent("absent")

    # Never restore competing daemons unless the owned service was stopped.
    if source_script("auto-cpufreq-remove.sh", "--source"):
        return 1
    if not preserve_power and (not install or disable_power) and source_script("auto-cpufreq-power-state.sh", "restore"):
        return 1

    for path in runtime_paths:
        if path.is_symlink() or (path.exists() and not path.is_file()):
            print(f"Error: refusing to remove an unexpected runtime path: {path}")
            return 1
        if install and path in previous_runtime:
            if path == auto_cpufreq_stats_path and (
                not path.exists() or path.read_bytes() != previous_stats
            ):
                path.write_bytes(previous_stats)
            continue
        if not preserve_runtime:
            path.unlink(missing_ok=True)
    for path in reversed(helpers):
        if install and path in previous_helpers:
            if previous_helpers[path] != 0o755:
                path.chmod(previous_helpers[path])
            continue
        path.unlink(missing_ok=True)
    if not install or not preserve_runtime:
        intent.unlink(missing_ok=True)
    if not install:
        remove_complete_msg()
    return 1 if install else 0


def deploy_daemon():
    if is_source_installation():
        return _source_daemon_operation(install=True)
    print("\n" + "-" * 21 + " Deploying auto-cpufreq as a daemon " + "-" * 22 + "\n")

    cpufreqctl() # deploy cpufreqctl script func call

    bluetooth_disable() # turn off bluetooth on boot

    auto_cpufreq_stats_path.touch(exist_ok=True)

    print("\n* Deploy auto-cpufreq install script")
    copy(SCRIPTS_DIR / "auto-cpufreq-install.sh", "/usr/local/bin/auto-cpufreq-install")
    call(["chmod", "a+x", "/usr/local/bin/auto-cpufreq-install"])

    print("\n* Deploy auto-cpufreq remove script")
    copy(SCRIPTS_DIR / "auto-cpufreq-remove.sh", "/usr/local/bin/auto-cpufreq-remove")
    call(["chmod", "a+x", "/usr/local/bin/auto-cpufreq-remove"])

    # output warning if gnome power profile is running
    gnome_power_detect_install()
    gnome_power_svc_disable()

    tuned_svc_disable()

    tlp_service_detect() # output warning if TLP service is detected

    return call("/usr/local/bin/auto-cpufreq-install", shell=True)

def remove_daemon():
    if is_source_installation():
        return _source_daemon_operation(install=False)
    # check if auto-cpufreq is installed
    if not os.path.exists("/usr/local/bin/auto-cpufreq-remove"):
        print("\nauto-cpufreq daemon is not installed.\n")
        sys.exit(1)

    print("\n" + "-" * 21 + " Removing auto-cpufreq daemon " + "-" * 22 + "\n")

    # Keep the removal entry point and local runtime state until the init
    # system cleanup succeeds. Restoring competing services before that point
    # could leave them running alongside an auto-cpufreq daemon that failed to
    # stop, and would make a failed removal unsafe to retry.
    remove_status = call("/usr/local/bin/auto-cpufreq-remove", shell=True)
    if remove_status != 0:
        return remove_status

    bluetooth_enable() # turn on bluetooth on boot

    # output warning if gnome power profile is stopped
    gnome_power_rm_reminder()
    gnome_power_svc_enable()

    tuned_svc_enable()

    # remove auto-cpufreq-remove
    os.remove("/usr/local/bin/auto-cpufreq-remove")

    # delete override pickle if it exists
    if os.path.exists(governor_override_state):  os.remove(governor_override_state)

    # delete stats file
    if auto_cpufreq_stats_path.exists():
        if auto_cpufreq_stats_file is not None: auto_cpufreq_stats_file.close()
        auto_cpufreq_stats_path.unlink()

    cpufreqctl_restore() # restore original cpufrectl script
    return 0

def gov_check():
    for gov in AVAILABLE_GOVERNORS:
        if gov not in ALL_GOVERNORS:
            print("\n" + "-" * 18 + " Checking for necessary scaling governors " + "-" * 19 + "\n")
            sys.exit("ERROR:\n\nCouldn't find any of the necessary scaling governors.\n")

def root_check():
    if not os.geteuid() == 0:
        print("\n" + "-" * 33 + " Root check " + "-" * 34 + "\n")
        print("ERROR:\n\nMust be run root for this functionality to work, i.e: \nsudo " + app_name)
        footer()
        exit(1)

def countdown(s):
    # Fix for wrong stats output and "TERM environment variable not set"
    os.environ["TERM"] = "xterm"

    print("\t\t\"auto-cpufreq\" is about to refresh ", end = "")

    # empty log file if size is larger then 10mb
    if auto_cpufreq_stats_file is not None:
        log_size = os.path.getsize(auto_cpufreq_stats_path)
        if log_size >= 1e+7:
            auto_cpufreq_stats_file.seek(0)
            auto_cpufreq_stats_file.truncate(0)

    # auto-refresh counter
    for remaining in range(s, -1, -1):
        if remaining <= 3 and remaining >= 0: print(".", end="", flush=True)
        sleep(s/3)

    print("\n\t\tExecuted on:", getoutput('date'))

# get cpu usage + system load for (last minute)
def get_load():    
    cpuload = psutil.cpu_percent(interval=1) # get CPU utilization as a percentage
    load1m, _, _ = os.getloadavg() # get system/CPU load

    print("\nTotal CPU usage:", cpuload, "%")
    print("Total system load: {:.2f}".format(load1m))
    from auto_cpufreq.modules.system_info import SystemInfo

    print("Average temp. of all cores: {:.2f} °C \n".format(SystemInfo.avg_temp()))

    return cpuload, load1m

def display_system_load_avg(): print(" (load average: {:.2f}, {:.2f}, {:.2f})".format(*os.getloadavg()))

CPU_SYSFS_ROOT = Path("/sys/devices/system/cpu")
EPB_TARGET_VALUES = {
    "performance": "0",
    "balance_performance": "4",
    "default": "6",
    "balance_power": "8",
    "power": "15",
}
EPB_VALUE_NAMES = {value: name for name, value in EPB_TARGET_VALUES.items()}


def get_cpu_setting_state(relative_path):
    paths = list(CPU_SYSFS_ROOT.glob(f"cpu[0-9]*/{relative_path}"))
    if not paths:
        return None

    values = set()
    for path in paths:
        try:
            values.add(path.read_text().strip())
        except OSError:
            return None

    if len(values) > 1:
        return "mixed"
    return values.pop()


def normalize_epb_target(value):
    value = str(value).strip()
    if value.isdigit() and 0 <= int(value) <= 15:
        return str(int(value))
    return EPB_TARGET_VALUES.get(value)


def format_epb_state(value):
    if value is None:
        return "unknown"
    if value == "mixed":
        return value
    return EPB_VALUE_NAMES.get(value, value)


def get_frequency_request_state(freq_type, target):
    policy_paths = sorted((CPU_SYSFS_ROOT / "cpufreq").glob("policy[0-9]*"))
    if not policy_paths:
        policy_paths = sorted(CPU_SYSFS_ROOT.glob("cpu[0-9]*/cpufreq"))
    if not policy_paths:
        return None, []

    values = []
    in_effect = True

    for policy in policy_paths:
        try:
            current = int((policy / freq_type).read_text().strip())
            hw_min = int((policy / "cpuinfo_min_freq").read_text().strip())
            hw_max = int((policy / "cpuinfo_max_freq").read_text().strip())

            if freq_type == "scaling_max_freq":
                expected = min(max(target, hw_min), hw_max)
            else:
                current_max = int(
                    (policy / "scaling_max_freq").read_text().strip()
                )
                expected = min(max(target, hw_min), current_max)
        except (OSError, ValueError):
            return None, []

        values.append(current)
        if current != expected:
            in_effect = False

    return in_effect, values


def format_frequency_effective(values):
    if not values:
        return "unknown"

    minimum = round(min(values) / 1000)
    maximum = round(max(values) / 1000)

    if minimum == maximum:
        return f"{minimum} MHz"
    return f"{minimum}-{maximum} MHz across CPU policies"


# set minimum and maximum CPU frequencies
def set_frequencies(power_supply):
    """
    Set configured frequency limits.

    Effective values are checked per CPUFreq policy because heterogeneous
    policies may clamp the same request to different hardware limits.
    """
    frequency = {
        "scaling_max_freq": {
            "cmdargs": "--frequency-max",
            "minmax": "maximum",
        },
        "scaling_min_freq": {
            "cmdargs": "--frequency-min",
            "minmax": "minimum",
        },
    }

    set_frequencies.max_limit = int(
        getoutput("cpufreqctl.auto-cpufreq --frequency-max-limit")
    )
    set_frequencies.min_limit = int(
        getoutput("cpufreqctl.auto-cpufreq --frequency-min-limit")
    )

    conf = config.get_config()
    targets = {}

    for freq_type in frequency:
        default = (
            set_frequencies.max_limit
            if freq_type == "scaling_max_freq"
            else set_frequencies.min_limit
        )

        try:
            raw_value = (
                conf[power_supply][freq_type].strip()
                if conf.has_option(power_supply, freq_type)
                else str(default)
            )
            target = int(raw_value)
        except ValueError:
            print(f"Invalid value for '{freq_type}': {raw_value}")
            exit(1)

        if not set_frequencies.min_limit <= target <= set_frequencies.max_limit:
            print(
                f"Given value for '{freq_type}' is not within the allowed "
                f"frequencies {set_frequencies.min_limit}-"
                f"{set_frequencies.max_limit} kHz"
            )
            exit(1)

        targets[freq_type] = target

    if targets["scaling_min_freq"] > targets["scaling_max_freq"]:
        print(
            "Given value for 'scaling_min_freq' "
            f"({targets['scaling_min_freq']} kHz) exceeds "
            "'scaling_max_freq' "
            f"({targets['scaling_max_freq']} kHz)"
        )
        exit(1)

    # Keep maximum before minimum. Lowering max may clamp the current minimum,
    # while raising max first allows a higher requested minimum to be applied.
    for freq_type, details in frequency.items():
        target = targets[freq_type]
        target_mhz = round(target / 1000)

        in_effect, before = get_frequency_request_state(freq_type, target)
        if in_effect is True:
            if auto_cpufreq_stats_file is None:
                print(
                    f'{details["minmax"].capitalize()} CPU frequency request '
                    f"{target_mhz} MHz already in effect "
                    f"(effective: {format_frequency_effective(before)}, no change)"
                )
            continue

        result = run([
            "cpufreqctl.auto-cpufreq",
            details["cmdargs"],
            f"--set={target}",
        ])

        in_effect, after = get_frequency_request_state(freq_type, target)
        effective = format_frequency_effective(after)

        if in_effect is True:
            if result.returncode != 0:
                print(
                    f'{details["minmax"].capitalize()} CPU frequency request '
                    f"{target_mhz} MHz is in effect "
                    f"(effective: {effective}, "
                    f"cpufreqctl status: {result.returncode})"
                )
            elif before == after:
                print(
                    f'{details["minmax"].capitalize()} CPU frequency request '
                    f"{target_mhz} MHz accepted "
                    f"(effective: {effective}, no change)"
                )
            else:
                print(
                    f'Applied {details["minmax"]} CPU frequency request '
                    f"{target_mhz} MHz (effective: {effective})"
                )
        elif result.returncode != 0:
            print(
                f'Failed to apply {details["minmax"]} CPU frequency request '
                f"{target_mhz} MHz (effective: {effective}, "
                f"cpufreqctl status: {result.returncode})"
            )
        else:
            print(
                f'{details["minmax"].capitalize()} CPU frequency request '
                f"{target_mhz} MHz returned success, but the effective state "
                f"could not be verified (current: {effective})"
            )

def set_platform_profile(conf, profile):
    if not hasattr(set_platform_profile, "last_applied_platform_profile"):
        set_platform_profile.last_applied_platform_profile = {}

    cache = set_platform_profile.last_applied_platform_profile

    global last_applied_config_section
    if last_applied_config_section != profile:
        cache.pop(profile, None)

    if not conf.has_option(profile, "platform_profile"):
        cache.pop(profile, None)
        return

    pp = conf[profile]["platform_profile"]
    if cache.get(profile) != pp:
        cache.pop(profile, None)

    def is_platform_profile_enforced():
        try:
            return conf.getboolean(
                profile,
                "enforce_platform_profile",
                fallback=True,
            )
        except ValueError:
            raw_value = conf[profile].get("enforce_platform_profile", "")
            print(
                "Invalid boolean value for 'enforce_platform_profile' "
                f"in profile '{profile}': {raw_value!r}. "
                "Using default value True."
            )
            return True

    if (
        not is_platform_profile_enforced()
        and last_applied_config_section == profile
        and cache.get(profile) == pp
    ):
        return

    snapshot = platform_profile.snapshot()

    if not snapshot.devices:
        print("Not setting Platform Profile (not supported by system)")
        return

    current = snapshot.current
    available = snapshot.available_profiles

    if pp == "custom" and snapshot.control_is_aggregate:
        print(
            'Not setting Platform Profile to "custom" '
            "(the aggregate control does not accept custom)"
        )
        return

    if snapshot.choices_known:
        if pp not in available:
            available_display = ", ".join(available) or "none"
            print(
                f'Not setting Platform Profile to "{pp}" '
                f"(available: {available_display})"
            )
            return
    elif current != pp:
        print(
            f'Not setting Platform Profile to "{pp}" '
            "(available profiles could not be determined safely)"
        )
        return

    # If choices are known, validity was checked above. If choices are
    # temporarily unavailable, an already-effective value is still a safe
    # no-op because no sysfs write is required.
    if current == pp:
        print(f'Platform Profile already set to "{pp}" (no change)')
        cache[profile] = pp
        return

    if not snapshot.control_available:
        print(
            "Not setting Platform Profile "
            "(safe platform profile control is unavailable)"
        )
        return

    try:
        result = run(
            ["cpufreqctl.auto-cpufreq", "--pp", f"--set={pp}"]
        )
    except OSError as error:
        print(
            f'Failed to set Platform Profile to "{pp}" '
            f"(cpufreqctl could not be executed: {error})"
        )
        return

    final_snapshot = platform_profile.snapshot()
    current = final_snapshot.current

    if (
        result.returncode == 0
        and current == pp
        and not (pp == "custom" and final_snapshot.control_is_aggregate)
    ):
        print(f'Set Platform Profile to "{pp}"')
        cache[profile] = pp
        return

    current_display = current if current is not None else "unknown"
    print(
        f'Failed to set Platform Profile to "{pp}" '
        f'(current: "{current_display}", '
        f"cpufreqctl status: {result.returncode})"
    )

def set_energy_perf_bias(conf, profile):
    if Path("/sys/devices/system/cpu/intel_pstate").exists() is False:
        print('Not setting EPB (not supported by system)')
        return
    epb = "balance_performance" if profile == "charger" else "balance_power"
    if conf.has_option(profile, "energy_perf_bias"):
        epb = conf[profile]["energy_perf_bias"]

    target = normalize_epb_target(epb)
    current = get_cpu_setting_state("power/energy_perf_bias")

    if target is not None and current == target:
        print(f'EPB already set to "{epb}" (no change)')
        return

    result = run(["cpufreqctl.auto-cpufreq", "--epb", f"--set={epb}"])
    current = get_cpu_setting_state("power/energy_perf_bias")

    if target is not None and current == target:
        print(f'Set EPB to "{epb}"')
    else:
        print(
            f'Failed to set EPB to "{epb}" '
            f'(current: "{format_epb_state(current)}", cpufreqctl status: {result.returncode})'
        )


def set_energy_perf_preference(epp):
    current = get_cpu_setting_state("cpufreq/energy_performance_preference")

    if epp != "default" and current == epp:
        print(f'EPP already set to "{epp}" (no change)')
        return

    result = run(["cpufreqctl.auto-cpufreq", "--epp", f"--set={epp}"])
    current = get_cpu_setting_state("cpufreq/energy_performance_preference")

    if epp == "default" and result.returncode == 0:
        current_display = current if current is not None else "unknown"
        print(f'Set EPP to "default" (current: "{current_display}")')
    elif current == epp:
        print(f'Set EPP to "{epp}"')
    else:
        current_display = current if current is not None else "unknown"
        print(
            f'Failed to set EPP to "{epp}" '
            f'(current: "{current_display}", cpufreqctl status: {result.returncode})'
        )


HWP_DYNAMIC_BOOST_PATH = Path(
    "/sys/devices/system/cpu/intel_pstate/hwp_dynamic_boost"
)

INTEL_PSTATE_STATUS_PATH = Path(
    "/sys/devices/system/cpu/intel_pstate/status"
)


def intel_pstate_active():
    try:
        return INTEL_PSTATE_STATUS_PATH.read_text().strip() == "active"
    except OSError:
        return False


def get_configured_hwp_dynamic_boost(conf, profile):
    if not conf.has_option(profile, "hwp_dynamic_boost"):
        return None

    try:
        return conf.getboolean(profile, "hwp_dynamic_boost")
    except ValueError:
        raw_value = conf[profile].get("hwp_dynamic_boost", "")
        print(
            f'Invalid boolean value for "hwp_dynamic_boost" '
            f'in [{profile}]: {raw_value!r}. Ignoring setting.'
        )
        return None


def get_hwp_dynamic_boost_target(conf, profile):
    if conf.has_option(profile, "hwp_dynamic_boost"):
        configured = get_configured_hwp_dynamic_boost(conf, profile)
        if configured is None:
            return None
        if not HWP_DYNAMIC_BOOST_PATH.exists():
            print(
                f'Not setting HWP dynamic boost for [{profile}] '
                '(not supported by system)'
            )
            return None
        return configured

    if not HWP_DYNAMIC_BOOST_PATH.exists():
        return None

    return profile == "charger"


def get_hwp_dynamic_boost():
    """Return the current HWP Dynamic Boost state, or None if unavailable."""
    try:
        value = HWP_DYNAMIC_BOOST_PATH.read_text().strip()
    except OSError:
        return None

    if value == "1":
        return True
    if value == "0":
        return False
    return None


def set_hwp_dynamic_boost(enabled):
    if not HWP_DYNAMIC_BOOST_PATH.exists():
        print("Not setting HWP dynamic boost (not supported by system)")
        return False

    current_value = get_hwp_dynamic_boost()
    if current_value == enabled:
        return True

    value = "1" if enabled else "0"

    try:
        HWP_DYNAMIC_BOOST_PATH.write_text(f"{value}\n")
    except OSError as error:
        print(f"Failed to set HWP dynamic boost to {value}: {error}")
        return False

    if get_hwp_dynamic_boost() != enabled:
        print(f"Failed to verify HWP dynamic boost state after setting to {value}")
        return False

    print(f"Setting HWP dynamic boost to: {value}")
    return True


def set_powersave():
    conf = config.get_config()
    override = get_override()
    gov = override if override in ("powersave", "performance") else (
        conf["battery"]["governor"]
        if conf.has_option("battery", "governor")
        else AVAILABLE_GOVERNORS_SORTED[-1]
    )
    print(f'Setting to use: "{gov}" governor')
    if override != "default": print("Warning: governor overwritten using `--force` flag.")
    try:
        result = run(
            ["cpufreqctl.auto-cpufreq", "--governor", f"--set={gov}"]
        )
    except OSError as error:
        print(f'Failed to set "{gov}" governor: {error}')
        footer()
        return
    if result.returncode != 0:
        print(f'Failed to set "{gov}" governor')
        footer()
        return

    target_dynboost = get_hwp_dynamic_boost_target(conf, "battery")
    hwp_disable_failed = False
    if target_dynboost is False and HWP_DYNAMIC_BOOST_PATH.exists():
        hwp_disable_failed = not set_hwp_dynamic_boost(False)

    if Path("/sys/devices/system/cpu/cpu0/cpufreq/energy_performance_preference").exists() is False:
        print('Not setting EPP (not supported by system)')
    else:
        dynboost_enabled = get_hwp_dynamic_boost()
        pstate_active = intel_pstate_active()

        if hwp_disable_failed:
            print('Not setting EPP (HWP dynamic boost could not be disabled)')
        elif dynboost_enabled and target_dynboost is None: print('Not setting EPP (dynamic boosting is enabled)')
        elif pstate_active and gov == "performance":
            print('Not setting EPP (intel_pstate performance governor controls EPP as "performance")')
        else:
            if conf.has_option("battery", "energy_performance_preference"):
                epp = conf["battery"]["energy_performance_preference"]
                set_energy_perf_preference(epp)
            else:
                set_energy_perf_preference("balance_power")

    if target_dynboost is True:
        set_hwp_dynamic_boost(True)

    set_energy_perf_bias(conf, "battery")
    set_platform_profile(conf, "battery")
    global last_applied_config_section
    last_applied_config_section = "battery"


    cpuload, load1m= get_load()

    auto = conf["battery"]["turbo"] if conf.has_option("battery", "turbo") else "auto"
    auto = get_turbo_override() if (get_turbo_override() != "auto") else auto # Override turbo if override file is present, otherwise stick to config.

    if auto == "always":
        print("Configuration file enforces turbo boost")
        set_turbo(True)
    elif auto == "never":
        print("Configuration file disables turbo boost")
        set_turbo(False)
    else:
        if psutil.cpu_percent(percpu=False, interval=0.01) >= 30.0 or isclose(
            max(psutil.cpu_percent(percpu=True, interval=0.01)), 100
        ): print("High CPU load", end="")
        elif load1m > powersave_load_threshold: print("High system load", end="")
        else: print("Load optimal", end="")
        display_system_load_avg()

        if cpuload >= 20: set_turbo(True) # high cpu usage trigger
        else: # set turbo state based on average of all core temperatures
            from auto_cpufreq.modules.system_info import SystemInfo

            print(f"Optimal total CPU usage: {cpuload}%, high average core temp: {SystemInfo.avg_temp()}°C")
            set_turbo(False)

    set_frequencies("battery")
    footer()

def mon_powersave():
    cpuload, load1m = get_load()

    if psutil.cpu_percent(percpu=False, interval=0.01) >= 30.0 or isclose(
        max(psutil.cpu_percent(percpu=True, interval=0.01)), 100
    ): print("High CPU load", end="")
    elif load1m > powersave_load_threshold: print("High system load", end="")
    else: print("Load optimal", end="")
    display_system_load_avg()

    if cpuload >= 20: print("suggesting to set turbo boost: on") # high cpu usage trigger
    else: # set turbo state based on average of all core temperatures
        from auto_cpufreq.modules.system_info import SystemInfo

        print(f"Optimal total CPU usage: {cpuload}%, high average core temp: {SystemInfo.avg_temp()}°C")
        print("suggesting to set turbo boost: off")
    get_turbo()

    footer()

def set_performance():
    conf = config.get_config()
    override = get_override()
    gov = override if override in ("powersave", "performance") else (
        conf["charger"]["governor"]
        if conf.has_option("charger", "governor")
        else AVAILABLE_GOVERNORS_SORTED[0]
    )

    print(f'Setting to use: "{gov}" governor')
    if override != "default": print("Warning: governor overwritten using `--force` flag.")
    try:
        result = run(
            ["cpufreqctl.auto-cpufreq", "--governor", f"--set={gov}"]
        )
    except OSError as error:
        print(f'Failed to set "{gov}" governor: {error}')
        footer()
        return
    if result.returncode != 0:
        print(f'Failed to set "{gov}" governor')
        footer()
        return

    target_dynboost = get_hwp_dynamic_boost_target(conf, "charger")
    hwp_disable_failed = False
    if target_dynboost is False and HWP_DYNAMIC_BOOST_PATH.exists():
        hwp_disable_failed = not set_hwp_dynamic_boost(False)

    if not Path("/sys/devices/system/cpu/cpu0/cpufreq/energy_performance_preference").exists():
        print('Not setting EPP (not supported by system)')
    else:
        if Path("/sys/devices/system/cpu/intel_pstate").exists():
            dynboost_enabled = get_hwp_dynamic_boost()
            pstate_active = intel_pstate_active()

            if hwp_disable_failed:
                print('Not setting EPP (HWP dynamic boost could not be disabled)')
            elif dynboost_enabled and target_dynboost is None: print('Not setting EPP (dynamic boosting is enabled)')
            elif pstate_active and gov == "performance":
                print('Not setting EPP (intel_pstate performance governor controls EPP as "performance")')
            else:
                if conf.has_option("charger", "energy_performance_preference"):
                    epp = conf["charger"]["energy_performance_preference"]
                    set_energy_perf_preference(epp)
                else:
                    if pstate_active:
                        set_energy_perf_preference("performance")
                    else:
                        set_energy_perf_preference("balance_performance")
        elif Path("/sys/devices/system/cpu/amd_pstate").exists():
            amd_pstate_status_path = "/sys/devices/system/cpu/amd_pstate/status"

            if conf.has_option("charger", "energy_performance_preference"):
                epp = conf["charger"]["energy_performance_preference"]

                if Path(amd_pstate_status_path).exists() and open(amd_pstate_status_path, 'r').read().strip() == "active" and epp != "performance" and gov == "performance":
                    print(f'Warning "{epp} EPP cannot be used in performance governor')
                    print('Overriding EPP to "performance"')
                    epp = "performance"

                set_energy_perf_preference(epp)
            else:
                if Path(amd_pstate_status_path).exists() and open(amd_pstate_status_path, 'r').read().strip() == "active":
                    set_energy_perf_preference("performance")
                else:
                    set_energy_perf_preference("balance_performance")

    if target_dynboost is True:
        set_hwp_dynamic_boost(True)
    
    set_energy_perf_bias(conf, "charger")
    set_platform_profile(conf, "charger")
    global last_applied_config_section
    last_applied_config_section = "charger"

    cpuload, load1m = get_load()
    auto = conf["charger"]["turbo"] if conf.has_option("charger", "turbo") else "auto"
    auto = get_turbo_override() if (get_turbo_override() != "auto") else auto # Override turbo if override file is present, otherwise stick to config.

    if auto == "always":
        print("Configuration file enforces turbo boost")
        set_turbo(True)
    elif auto == "never":
        print("Configuration file disables turbo boost")
        set_turbo(False)
    else:
        from auto_cpufreq.modules.system_info import SystemInfo

        if (
            psutil.cpu_percent(percpu=False, interval=0.01) >= 20.0
            or max(psutil.cpu_percent(percpu=True, interval=0.01)) >= 75
        ):
            print("High CPU load", end=""), display_system_load_avg()

            if cpuload >= 20: set_turbo(True) # high cpu usage trigger
            elif SystemInfo.avg_temp() >= 70: # set turbo state based on average of all core temperatures
                print(f"Optimal total CPU usage: {cpuload}%, high average core temp: {SystemInfo.avg_temp()}°C")
                set_turbo(False)
            else: set_turbo(True)
        elif load1m >= performance_load_threshold:

            print("High system load", end=""), display_system_load_avg()
            if cpuload >= 20: set_turbo(True) # high cpu usage trigger
            elif SystemInfo.avg_temp() >= 65: # set turbo state based on average of all core temperatures
                print(f"Optimal total CPU usage: {cpuload}%, high average core temp: {SystemInfo.avg_temp()}°C")
                set_turbo(False)
            else: set_turbo(True)
        else:
            print("Load optimal", end=""), display_system_load_avg()
            if cpuload >= 20: set_turbo(True) # high cpu usage trigger
            else: # set turbo state based on average of all core temperatures
                print(f"Optimal total CPU usage: {cpuload}%, high average core temp: {SystemInfo.avg_temp()}°C")
                set_turbo(False)
    set_frequencies("charger")
    footer()

def mon_performance():
    from auto_cpufreq.modules.system_info import SystemInfo
    cpuload, load1m = get_load()

    if (
        psutil.cpu_percent(percpu=False, interval=0.01) >= 20.0
        or max(psutil.cpu_percent(percpu=True, interval=0.01)) >= 75
    ):
        print("High CPU load", end=""), display_system_load_avg()
        

        if cpuload >= 20: # high cpu usage trigger
            print("suggesting to set turbo boost: on")
            get_turbo()
        # set turbo state based on average of all core temperatures
        elif cpuload <= 25 and SystemInfo.avg_temp() >= 70:
            print(f"Optimal total CPU usage: {cpuload}%, high average core temp: {SystemInfo.avg_temp()}°C")
            print("suggesting to set turbo boost: off")
            get_turbo()
        else:
            print("suggesting to set turbo boost: on")
            get_turbo()
    elif load1m > performance_load_threshold:
        print("High system load", end=""), display_system_load_avg()
        if cpuload >= 20: # high cpu usage trigger
            print("suggesting to set turbo boost: on")
            get_turbo()
        elif cpuload <= 25 and SystemInfo.avg_temp() >= 65: # set turbo state based on average of all core temperatures
            print(f"Optimal total CPU usage: {cpuload}%, high average core temp: {SystemInfo.avg_temp()}°C")
            print("suggesting to set turbo boost: off")
            get_turbo()
        else:
            print("suggesting to set turbo boost: on")
            get_turbo()
    else:
        print("Load optimal", end=""), display_system_load_avg()
        if cpuload >= 20: # high cpu usage trigger
            print("suggesting to set turbo boost: on")
            get_turbo()
        elif cpuload <= 25 and SystemInfo.avg_temp() >= 60: # set turbo state based on average of all core temperatures
            print(f"Optimal total CPU usage: {cpuload}%, high average core temp: {SystemInfo.avg_temp()}°C")
            print("suggesting to set turbo boost: off")
            get_turbo()
        else:
            print("suggesting to set turbo boost: on")
            get_turbo()
    footer()

def set_autofreq():
    """
    set cpufreq governor based if device is charging
    """
    print("\n" + "-" * 28 + " CPU frequency scaling " + "-" * 28 + "\n")

    # determine which power profile should be used
    if charging():
        print("Battery is: charging\n")
        set_performance()
    else:
        print("Battery is: discharging\n")
        set_powersave()

def mon_autofreq():
    """
    make cpufreq suggestions
    :return:
    """
    print("\n" + "-" * 28 + " CPU frequency scaling " + "-" * 28 + "\n")

    # determine which governor should be used
    if charging():
        print("Battery is: charging\n")
        get_current_gov()
        print(f'Suggesting use of "{AVAILABLE_GOVERNORS_SORTED[0]}" governor')
        mon_performance()
    else:
        print("Battery is: discharging\n")
        get_current_gov()
        print(f'Suggesting use of "{AVAILABLE_GOVERNORS_SORTED[-1]}" governor')
        mon_powersave()

def python_info():
    print("Python:", platform.python_version())
    print("psutil package:", psutil.__version__)
    print("platform package:", platform.__version__)
    print("click package:", click.__version__)
    print("distro package:", distro.__version__)

def device_info(): print("Computer type:", getoutput("dmidecode --string chassis-type"))

def distro_info():
    dist = "UNKNOWN distro"
    version = "UNKNOWN version"
    if IS_INSTALLED_WITH_SNAP:
        try:
            host_os_release = "/var/lib/snapd/hostfs/etc/os-release"
            if not os.path.exists(host_os_release):
                host_os_release = "/var/lib/snapd/hostfs/usr/lib/os-release"

            if os.path.exists(host_os_release):
                host_distro = distro.LinuxDistribution(
                    include_lsb=False,
                    os_release_file=host_os_release,
                    distro_release_file="",
                )
                dist = host_distro.name(pretty=False) or "UNKNOWN"
                version = host_distro.version() or "UNKNOWN"
        except (OSError, UnicodeError, ValueError) as e:
            print(repr(e))
        dist = f"{dist} {version}".strip()
    else:  # get distro information
        dist = f"{distro.name(pretty=False)} {distro.version()}".strip()

    print("Linux distro: " + dist)
    print("Linux kernel: " + platform.release())
def sysinfo():
    """
    get system information
    """
    # processor_info
    model_name = getoutput("grep -E 'model name' /proc/cpuinfo -m 1").split(":")[-1]
    print(f"Processor:{model_name}")

    # get core count
    total_cpu_count = int(getoutput("nproc"))
    print("Cores:", total_cpu_count)

    # get architecture
    cpu_arch = platform.machine()
    print("Architecture:", cpu_arch)

    # get driver
    driver = getoutput("cpufreqctl.auto-cpufreq --driver")
    print("Driver: " + driver)

    config_path = config.path if config.has_config() else None
    if config_path is None:
        from auto_cpufreq.config.config import find_config_file
        config_path = find_config_file(None)
    if os.path.isfile(config_path):
        print(f"\nUsing settings defined in {config_path}")

    # get usage and freq info of cpus
    usage_per_cpu = psutil.cpu_percent(interval=1, percpu=True)
    # psutil current freq not used, gives wrong values with offline cpu's
    minmax_freq_per_cpu = psutil.cpu_freq(percpu=True)

    # max and min freqs, psutil reports wrong max/min freqs with offline cores with percpu=False
    max_freq = max([freq.max for freq in minmax_freq_per_cpu])
    min_freq = min([freq.min for freq in minmax_freq_per_cpu])
    print("\n" + "-" * 30 + " Current CPU stats " + "-" * 30 + "\n")
    print(f"CPU max frequency: {max_freq:.0f} MHz")
    print(f"CPU min frequency: {min_freq:.0f} MHz\n")

    # get coreid's and frequencies of online cpus by parsing /proc/cpuinfo
    coreid_info = getoutput("grep -E 'processor|cpu MHz|core id' /proc/cpuinfo").split("\n")
    cpu_core = dict()
    freq_per_cpu = []
    for i in range(0, len(coreid_info), 3):
        # ensure that indices are within the valid range, before accessing the corresponding elements
        if i + 1 < len(coreid_info): freq_per_cpu.append(float(coreid_info[i + 1].split(":")[-1]))
        else: continue # handle the case where the index is out of range
        # ensure that indices are within the valid range, before accessing the corresponding elements
        cpu = int(coreid_info[i].split(":")[-1])
        if i + 2 < len(coreid_info):
            core = int(coreid_info[i + 2].split(":")[-1])
            cpu_core[cpu] = core
        else: continue # handle the case where the index is out of range

    online_cpu_count = len(cpu_core)
    offline_cpus = [str(cpu) for cpu in range(total_cpu_count) if cpu not in cpu_core]

    # temperatures
    temp_sensors = psutil.sensors_temperatures()
    temp_per_cpu = [float("nan")] * online_cpu_count
    try:
        # the priority for CPU temp is as follows: coretemp sensor -> sensor with CPU in the label -> acpi -> k10temp
        if "coretemp" in temp_sensors:
            # list labels in 'coretemp'
            core_temp_labels = [temp.label for temp in temp_sensors["coretemp"]]
            for i, cpu in enumerate(cpu_core):
                # get correct index in temp_sensors
                core = cpu_core[cpu]
                cpu_temp_index = core_temp_labels.index(f"Core {core}")
                temp_per_cpu[i] = temp_sensors["coretemp"][cpu_temp_index].current
        else:
            # iterate over all sensors
            for sensor in temp_sensors:
                # iterate over all temperatures in the current sensor
                for temp in temp_sensors[sensor]:
                    if ('CPU' in temp.label or 'Tctl' in temp.label) and temp.current != 0:
                        temp_per_cpu = [temp.current] * online_cpu_count
                        break
                else: continue
                break
            else:
                for sensor in ["acpitz", "k10temp", "zenpower"]:
                    if sensor in temp_sensors and temp_sensors[sensor][0].current != 0:
                        temp_per_cpu = [temp_sensors[sensor][0].current] * online_cpu_count
                        break
    except Exception as e: print(repr(e))

    print("Core\tUsage\tTemperature\tFrequency")
    for (cpu, usage, freq, temp) in zip(cpu_core, usage_per_cpu, freq_per_cpu, temp_per_cpu):
        print(f"CPU{cpu}    {usage:>5.1f}%       {temp:>3.0f} °C     {freq:>5.0f} MHz")

    if offline_cpus: print(f"\nDisabled CPUs: {','.join(offline_cpus)}")

    # print current fan speed (only if > 0)
    current_fans = list(psutil.sensors_fans())
    for current_fan in current_fans:
        fan_speed = psutil.sensors_fans()[current_fan][0].current
        if fan_speed:
            print(f"\nCPU fan speed: {fan_speed} RPM")

def read_stats():
    if os.path.isfile(auto_cpufreq_stats_path): call(["tail", "-n 50", "-f", str(auto_cpufreq_stats_path)], stderr=DEVNULL)
    footer()

# check if program (argument) is running
def is_running(program, argument):
    # iterate over all processes found by psutil
    # and find the one with name and args passed to the function
    for p in psutil.process_iter():
        try: cmd = p.cmdline()
        except (psutil.AccessDenied, psutil.NoSuchProcess, psutil.ZombieProcess, OSError): continue
        for s in filter(lambda x: program in x, cmd):
            if argument in cmd: return True


def daemon_is_running():
    """Return whether the auto-cpufreq daemon is currently active."""
    if is_running("auto-cpufreq", "--daemon"):
        return True

    if IS_INSTALLED_WITH_SNAP:
        return SNAP_DAEMON_CHECK == "enabled"

    if not Path("/run/systemd/system").is_dir():
        return False

    try:
        return call(
            [
                "systemctl",
                "is-active",
                "--quiet",
                "auto-cpufreq.service",
            ],
            stdout=DEVNULL,
            stderr=DEVNULL,
        ) == 0
    except OSError:
        return False

def daemon_running_msg():
    print("\n" + "-" * 24 + " auto-cpufreq running " + "-" * 30 + "\n")
    print(
        "ERROR: auto-cpufreq is running in daemon mode.\n\n"
        "Live stats of CPU/system load monitoring and optimization can be seen by running:\n"
        "auto-cpufreq --stats\n\n"
        "Otherwise make sure to stop the daemon before running with --live or --monitor mode"
    )
    footer()

def daemon_not_running_msg():
    print("\n" + "-" * 24 + " auto-cpufreq not running " + "-" * 30 + "\n")
    print(
        "ERROR: auto-cpufreq is not running in daemon mode.\n\nMake sure to run \"sudo auto-cpufreq --install\" first"
    )
    footer()

# check if auto-cpufreq --daemon is running
def running_daemon_check():
    if daemon_is_running():
        daemon_running_msg()
        exit(1)

# check if auto-cpufreq --daemon is not running
def not_running_daemon_check():
    if not is_running("auto-cpufreq", "--daemon"):
        daemon_not_running_msg()
        exit(1)
    elif IS_INSTALLED_WITH_SNAP and SNAP_DAEMON_CHECK == "disabled":
        daemon_not_running_msg()
        exit(1)
