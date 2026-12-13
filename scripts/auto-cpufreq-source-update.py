#!/usr/bin/env python3
"""Source updater that needs only the distribution's Python standard library."""

import argparse
import grp
import json
import os
import re
import stat
import sys
from contextlib import contextmanager
from fcntl import LOCK_EX, LOCK_NB, flock
from pathlib import Path
from shutil import rmtree
from subprocess import CalledProcessError, TimeoutExpired, run
from tempfile import mkdtemp
from urllib.request import Request, urlopen

ROOT = Path("/opt/auto-cpufreq")
LOCK_DIR = Path("/run/auto-cpufreq")
COMMAND = Path("/usr/local/bin/auto-cpufreq")
ICON = Path("/usr/share/pixmaps/auto-cpufreq.png")
POLICY = Path("/usr/share/polkit-1/actions/org.auto-cpufreq.pkexec.policy")
GITHUB = "https://github.com/AdnanHodzic/auto-cpufreq"
API = "https://api.github.com/repos/AdnanHodzic/auto-cpufreq/releases/latest"
VERSION = r"(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)"
STATES = {"absent", "enabled-active", "enabled-inactive", "disabled-active", "disabled-inactive"}


def version_parts(value):
    match = re.fullmatch("v?" + VERSION, value)
    if not match:
        raise ValueError(f"Unrecognized release version: {value!r}")
    return tuple(map(int, match.groups()))


def exists(path):
    return os.path.lexists(path)


def secure_path(path, *, directory=False, sticky=False, integration=False):
    info = path.lstat()
    proper_type = stat.S_ISDIR if directory else stat.S_ISREG
    reason = None
    if not proper_type(info.st_mode):
        reason = "unexpected file type or symbolic link"
    elif info.st_uid != 0:
        reason = f"owner UID {info.st_uid}, expected root"
    else:
        writable = info.st_mode & 0o022
        if directory and integration:
            # Debian allows root:staff 2775 on /usr/local (Policy 9.1.2).
            # Only the host integration directories get this exception.
            if info.st_gid == 0:
                writable &= ~0o020
            elif path in (Path("/usr/local"), Path("/usr/local/bin")):
                try:
                    if info.st_gid == grp.getgrnam("staff").gr_gid and stat.S_IMODE(info.st_mode) in (0o775, 0o2775):
                        writable &= ~0o020
                except KeyError:
                    pass
        if writable and not (directory and sticky and info.st_mode & stat.S_ISVTX):
            reason = f"unsafe permissions {stat.S_IMODE(info.st_mode):04o}, GID {info.st_gid}"
    if reason:
        raise PermissionError(f"Unsafe source updater path: {path} ({reason})")
    return info


def read_metadata(path):
    secure_path(path)
    return path.read_text(encoding="utf-8").strip()


def active_generation():
    secure_path(ROOT.parent, directory=True, integration=True)
    secure_path(ROOT, directory=True)
    current = ROOT / "current"
    if not exists(current):
        return None
    target = current.readlink()
    if not target.is_absolute():
        target = ROOT / target
    if target.parent != ROOT / "releases" or not re.fullmatch(r"[0-9a-f]{12}\.[a-zA-Z0-9]{8}", target.name):
        raise ValueError(f"Invalid active source generation: {target}")
    secure_path(target.parent, directory=True)
    if not exists(target):
        return None
    secure_path(target, directory=True)
    return target


def generation_version(generation, *, recovery=False):
    tag = read_metadata(generation / "release-tag")
    if not tag:
        raise ValueError("Development checkouts must be replaced using the source installer.")
    tagged_version = version_parts(tag)
    if not recovery or exists(generation / ".complete"):
        secure_path(generation / ".complete")
    # A surviving stable tag can identify a damaged generation, but cannot
    # make it healthy or excuse conflicting metadata.
    if recovery and not exists(generation / "version"):
        return tagged_version
    if version_parts(read_metadata(generation / "version")) != tagged_version:
        raise ValueError("The installed source version does not match its release tag.")
    return tagged_version


def installed_version(generation):
    if generation is not None:
        if exists(generation / "release-tag"):
            return generation_version(generation, recovery=True)
        # Only a pre-metadata legacy generation with pending migration intent
        # may use a prepared candidate. A missing tag alone is ambiguous.
        if exists(generation / "version") or not exists(ROOT / ".daemon-intent"):
            raise ValueError("The active source release tag is missing. Use the source installer for recovery.")
        secure_path(ROOT / ".daemon-intent")
    releases = ROOT / "releases"
    secure_path(releases, directory=True)
    versions = []
    complete = False
    for path in releases.iterdir():
        if not re.fullmatch(r"[0-9a-f]{12}\.[a-zA-Z0-9]{8}", path.name):
            continue
        secure_path(path, directory=True)
        if not exists(path / "release-tag"):
            if exists(path / "version"):
                if exists(path / ".complete"):
                    raise ValueError("A complete source generation is missing its release tag. Use the source installer for recovery.")
                # The installer writes version before release-tag. An early
                # interruption supplies a version floor, not a verified target.
                versions.append(version_parts(read_metadata(path / "version")))
            continue
        # Without an identified active generation, conflicting or development
        # metadata must not silently authorize a downgrade to an older release.
        versions.append(generation_version(path, recovery=True))
        if exists(path / ".complete"):
            complete = True
    if not complete:
        raise ValueError("No verified installed release version was found. Use the source installer for recovery.")
    # A missing current link must never cause an automatic downgrade.
    return max(versions)


@contextmanager
def operation_lock():
    LOCK_DIR.mkdir(mode=0o755, exist_ok=True)
    info = secure_path(LOCK_DIR, directory=True)
    inherited = os.environ.pop("AUTO_CPUFREQ_LOCK_FD", None)
    if inherited is None:
        fd = os.open(LOCK_DIR, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    else:
        if not re.fullmatch(r"[0-9]{1,10}", inherited) or not 3 <= int(inherited) < 2**31:
            raise PermissionError("Invalid inherited source installer lock descriptor.")
        fd = int(inherited)
        if not os.path.samestat(os.fstat(fd), info):
            raise PermissionError("Inherited descriptor is not the source installer lock.")
    try:
        if not os.path.samestat(os.fstat(fd), info):
            raise PermissionError("Source installer lock directory changed.")
        try:
            flock(fd, LOCK_EX | LOCK_NB)
        except BlockingIOError as error:
            raise RuntimeError("Another auto-cpufreq source installer operation is in progress.") from error
        yield fd
    finally:
        os.close(fd)


def latest_release():
    request = Request(API, headers={"Accept": "application/vnd.github+json", "User-Agent": "auto-cpufreq"})
    with urlopen(request, timeout=15) as response:
        release = json.load(response)
    if not isinstance(release, dict) or not isinstance(release.get("tag_name"), str):
        raise ValueError("Malformed GitHub release data.")
    tag = release["tag_name"]
    version_parts(tag)
    return tag


def command_version():
    try:
        secure_path(COMMAND.parent, directory=True, integration=True)
        secure_path(COMMAND)
        result = run([str(COMMAND), "--version"], text=True, capture_output=True, timeout=15)
    except (OSError, TimeoutExpired):
        return None
    match = re.search(r"(?m)^auto-cpufreq version:[ \t]*" + VERSION +
                      r"(?: \(git: [^)\r\n]+\))?[ \t]*$", result.stdout)
    if result.returncode == 0 and match:
        return tuple(map(int, match.groups()))
    return None


def gtk_runtime_healthy(generation):
    venv = generation / "venv"
    try:
        for directory in (venv, venv / "bin"):
            secure_path(directory, directory=True)
        for path in (venv / "bin/auto-cpufreq-gtk", COMMAND.with_name(COMMAND.name + "-gtk")):
            secure_path(path)
            if not os.access(path, os.X_OK):
                return False
        result = run(
            [str(venv / "bin/python"), "-I", "-", str(venv)],
            input="""from pathlib import Path
import sys
from auto_cpufreq.bin import auto_cpufreq_gtk
venv = Path(sys.argv[1]).resolve()
valid = Path(sys.prefix).resolve() == venv and Path(auto_cpufreq_gtk.__file__).resolve().is_relative_to(venv)
raise SystemExit(0 if valid else 1)
""",
            text=True, capture_output=True, timeout=15,
        )
        return result.returncode == 0
    except (OSError, TimeoutExpired):
        return False


def matching_file(path, template, mode):
    secure_path(path.parent, directory=True, integration=True)
    info = secure_path(path)
    secure_path(template)
    return stat.S_IMODE(info.st_mode) == mode and path.read_bytes() == template.read_bytes()


def validate_install_target(expected=None):
    # A rebuild cannot repair the host's directory policy. Reject it before
    # downloading or publishing, including when invoked by external recovery.
    directories = {ROOT.parent, COMMAND.parent, ICON.parent, POLICY.parent,
                   Path("/usr/share/applications")}
    for directory in sorted(directories, key=str):
        for parent in reversed((directory, *directory.parents)):
            if exists(parent):
                secure_path(parent, directory=True, integration=True)
    if expected is None or not exists(ROOT):
        return
    generation = active_generation()
    releases = ROOT / "releases"
    if exists(releases):
        secure_path(releases, directory=True)
        candidates = [generation] if generation is not None else list(releases.iterdir())
        if any(exists(path / "version") or exists(path / "release-tag") for path in candidates):
            if version_parts(expected) < installed_version(generation):
                raise ValueError("The recovery release is older than the installed version; refusing to downgrade.")


def healthy(generation, version):
    if generation is None or exists(ROOT / ".daemon-intent"):
        return False
    # Failed/restarting services need repair, not the normal up-to-date exit.
    # This read-only query can also be used by an unprivileged GTK check.
    try:
        if generation_version(generation) != version:
            return False
        share = generation / "share"
        scripts = share / "scripts"
        images = share / "images"
        for directory in (share, scripts, images):
            secure_path(directory, directory=True)
        if any(not secure_path(path).st_mode & stat.S_IROTH
               for path in (scripts / "style.css", images / "icon.png")):
            return False
        # Check the public wrapper before executing it. The desktop menu entry
        # is optional, since desktop-file-install may not be available.
        public_files = (
            (COMMAND, scripts / "auto-cpufreq-venv-wrapper", 0o755),
            (COMMAND.with_name(COMMAND.name + "-gtk"), scripts / "start_app", 0o755),
            (ICON, images / "icon.png", 0o644),
            (POLICY, scripts / POLICY.name, 0o644),
        )
        if not all(matching_file(*entry) for entry in public_files) \
            or command_version() != version or not gtk_runtime_healthy(generation):
            return False

        marker = exists(COMMAND.with_name(COMMAND.name + "-remove"))
        install_marker = exists(COMMAND.with_name(COMMAND.name + "-install"))
        power = exists(ROOT / ".power-state")
        if power:
            secure_path(ROOT / ".power-state", directory=True)
        cpufreqctl = (COMMAND.parent / "cpufreqctl.auto-cpufreq", scripts / "cpufreqctl.sh", 0o755)
        if marker or install_marker:
            helpers = (
                (COMMAND.with_name(COMMAND.name + "-remove"), scripts / "auto-cpufreq-remove.sh", 0o755),
                (COMMAND.with_name(COMMAND.name + "-install"), scripts / "auto-cpufreq-install.sh", 0o755),
                cpufreqctl,
            )
            if not all(matching_file(*entry) for entry in helpers):
                return False
        elif exists(cpufreqctl[0]) and not matching_file(*cpufreqctl):
            return False
        script = scripts / "auto-cpufreq-remove.sh"
        secure_path(script)
        result = run(["bash", str(script), "--source", "--health"],
                     text=True, capture_output=True, timeout=15)
        state = result.stdout.strip()
        if result.returncode == 11 and os.geteuid() != 0:
            # The static checks passed, but the supervisor is not accessible.
            # Let the privileged updater decide whether repair is needed.
            return None
        if result.returncode != 0 or state not in STATES:
            return False
        if state == "absent":
            # cpufreqctl can also be deployed by --debug without a daemon.
            return not (marker or install_marker or power)
        return marker and (power or state == "disabled-inactive")
    except (OSError, TimeoutExpired, ValueError):
        return False


def select_release():
    validate_install_target()
    generation = active_generation()
    installed = installed_version(generation)
    tag = latest_release()
    latest = version_parts(tag)
    if latest < installed:
        if healthy(generation, installed) is not False:
            return None, installed
        raise ValueError("The published release is older than the damaged installed version; refusing to downgrade.")
    if latest == installed and healthy(generation, installed) is not False:
        return None, installed
    return tag, installed


def staging_parent(value):
    if not value:
        raise ValueError("The update staging directory cannot be empty.")
    path = Path(os.path.abspath(value))
    # Root runs the downloaded installer. A user-controlled ancestor would
    # let that user rename/replace the checkout, even when mkdtemp is private.
    for part in reversed((path, *path.parents)):
        if not exists(part):
            part.mkdir(mode=0o755)
        secure_path(part, directory=True, sticky=part in (Path("/tmp"), Path("/var/tmp")),
                    integration=part == ROOT.parent)
    return path


def install_release(tag, parent, lock_fd):
    expected = ".".join(map(str, version_parts(tag)))
    source_dir = Path(mkdtemp(prefix="auto-cpufreq-", dir=staging_parent(parent)))
    print(f"Downloading release {tag} to {source_dir}", flush=True)
    try:
        env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
        env["GIT_TERMINAL_PROMPT"] = "0"
        ref = f"refs/tags/{tag}"
        commands = [
            ["git", "init", "--quiet", str(source_dir)],
            ["git", "fetch", "--no-tags", "--depth=1", GITHUB + ".git", f"{ref}:{ref}"],
            ["git", "checkout", "--detach", "--quiet", f"{ref}^{{commit}}"],
        ]
        for command in commands:
            run(command, cwd=source_dir, env=env, check=True, timeout=180)
        installer = source_dir / "auto-cpufreq-installer"
        markers = read_metadata(installer).splitlines()
        if not {"# auto-cpufreq-update-lock-v1", "# auto-cpufreq-update-version-v1"}.issubset(markers):
            raise ValueError("The downloaded release does not support the source update protocol. Use its installer manually.")
        env.update(AUTO_CPUFREQ_LOCK_FD=str(lock_fd), AUTO_CPUFREQ_UPDATE_VERSION=expected)
        run(["bash", str(installer), "--install"], cwd=source_dir,
            env=env, pass_fds=(lock_fd,), check=True)
        generation = active_generation()
        if generation is None or generation_version(generation) != version_parts(tag) or not healthy(generation, version_parts(tag)):
            raise RuntimeError("The installer did not leave a healthy selected release. Retry the update.")
    finally:
        try:
            rmtree(source_dir)
        except OSError as error:
            print(f"Warning: Failed to remove update staging directory {source_dir}: {error}", file=sys.stderr)


def main(argv=None):
    parser = argparse.ArgumentParser(description="auto-cpufreq source updater", allow_abbrev=False)
    actions = parser.add_mutually_exclusive_group(required=True)
    actions.add_argument("--update", nargs="?", const=str(ROOT / "source"))
    actions.add_argument("--check", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    try:
        if args.check:
            tag, _ = select_release()
            # A single tag, empty stdout when current, and nonzero on error
            # are the internal GTK protocol.
            if tag:
                print(tag)
            return 0
        if os.geteuid() != 0:
            raise PermissionError("Run the update as root (sudo auto-cpufreq --update).")
        with operation_lock() as lock_fd:
            tag, installed = select_release()
            if tag is None:
                print("auto-cpufreq is up to date")
                return 0
            print(f"Current version: v{'.'.join(map(str, installed))}\nLatest version: {tag}")
            if version_parts(tag) == installed:
                print("The existing release needs repair and will be reinstalled.")
            print("If installed, the auto-cpufreq daemon will be migrated during this update.")
            answer = input("Do you want to install this release? [Y/n]: ").strip().lower()
            if answer not in ("", "y", "yes"):
                print("Aborted")
                return 0
            install_release(tag, args.update, lock_fd)
            print(f"auto-cpufreq is installed with the latest release ({tag})")
            return 0
    except (ValueError, OSError, CalledProcessError, TimeoutExpired, RuntimeError, EOFError) as error:
        print(f"Source update failed: {error}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("\nSource update interrupted.", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
