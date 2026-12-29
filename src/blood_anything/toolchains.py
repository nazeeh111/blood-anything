"""Opt-in, user-local Blood release following. No system installs or project edits."""
from __future__ import annotations

from contextlib import contextmanager
import os
from pathlib import Path
import platform
import subprocess
import sys
import tarfile
import tempfile
import time

from .blood_releases import BLOOD, DEFAULT, latest, url_for, version_key
from .core import Problem, file_hash, open_seal, require, seal, within

_INTERVAL = 24 * 60 * 60
_PLATFORMS = {("darwin", "arm64"): "macos-arm64", ("linux", "x86_64"): "linux-x86_64",
              ("linux", "aarch64"): "linux-arm64", ("linux", "arm64"): "linux-arm64"}


def home():
    """Trust a per-user location, never a compiler selected by a checkout."""
    custom = os.getenv("BA_TOOLCHAIN_HOME")
    if custom:
        path = Path(custom)
        require(path.is_absolute(), "BA_TOOLCHAIN_HOME must be an absolute directory")
    else:
        path = Path.home() / ".local" / "share" / "blood-anything" / "toolchains"
    require(not path.is_symlink(), "refusing a symlinked toolchain directory")
    return path


def _platform():
    target = _PLATFORMS.get((sys.platform, platform.machine()))
    require(target, "managed Blood releases support Linux x64, Linux arm64 and macOS arm64")
    return target


def _state(root):
    path = root / "active.json"
    require(not path.is_symlink(), "refusing a symlinked toolchain selection")
    if not path.exists():
        return dict(schema=1, current=None, previous=None, follow=False, wasm=False, checked=0, known=None)
    state = open_seal(path)
    require(state["schema"] == 1 and type(state["checked"]) is int
            and type(state["follow"]) is type(state["wasm"]) is bool, "invalid toolchain settings")
    for version in (state["current"], state["previous"]):
        if version is not None:
            version_key(version)
    return state


def _tree(folder):
    require(folder.is_dir() and not folder.is_symlink(), "missing Blood SDK directory")
    files = {}
    for p in sorted(folder.rglob("*")):
        require(not p.is_symlink() and (p.is_dir() or p.is_file()), "unexpected SDK file type")
        if p.is_file():
            files[p.relative_to(folder).as_posix()] = file_hash(p)
    return files


def _installed(root, version):
    version_key(version)
    folder = root / (version + "-" + _platform())
    path = folder / "receipt.json"
    require(not folder.is_symlink() and path.is_file() and not path.is_symlink(),
            f"missing receipt for Blood {version}")
    receipt = open_seal(path)
    report = receipt["test"]
    src = receipt["release"]
    target = _platform()
    require(src["version"] == version == report["version"] and receipt["platform"] == target
            and report["status"] == "sampled" and report["checks"] > 0
            and "native" in report["targets"], "incorrect toolchain receipt")
    if version in BLOOD:
        require(src["sha256"] == BLOOD[version], "compiler package differs from bundled pins")
    files = _tree(folder / "sdk")
    executable = within(folder / "sdk", receipt["binary"])
    require(files == receipt["files"] and files.get(receipt["binary"]) == report["sha256"]
            and executable.name == "blood" and os.access(executable, os.X_OK), "installed SDK changed")
    return executable, receipt


def _unpack(archive, folder):
    """Extract only plain files and directories. Bound expanded size and member count."""
    require(hasattr(tarfile, "data_filter"), "managed toolchains need Python 3.12+ or tarfile.data_filter")
    size, names = 0, set()

    def validate(member):
        nonlocal size
        path = Path(member.name)
        size += member.size
        require((member.isfile() or member.isdir()) and not path.is_absolute() and ".." not in path.parts
                and path not in names and len(names) < 10000 and size <= 2**30, "unsafe or oversized Blood archive")
        names.add(path)

    try:
        with tarfile.open(archive, "r:gz") as package:
            # tarfile can re-run a filter when applying directory permissions.
            # Validate archive entries once before extracting any content.
            for member in package:
                validate(member)
            package.extractall(folder, filter="data")
    except tarfile.TarError as exc:
        raise Problem("invalid Blood archive") from exc
    matches = [p for p in folder.rglob("blood") if p.is_file() and os.access(p, os.X_OK)]
    require(len(matches) == 1, "expected exactly one Blood compiler in the official package")
    return matches[0]


def _download(target, release, path):
    version = release["version"]
    cache = os.environ.get("BA_TOOLCHAIN_CACHE")
    if cache:
        require(Path(cache).is_absolute(), "BA_TOOLCHAIN_CACHE must be an absolute directory")
        saved = Path(cache) / f"blood-{version}-{target}.tar.gz"
        if saved.exists() or saved.is_symlink():
            require(saved.is_file() and not saved.is_symlink() and file_hash(saved) == release["sha256"][target],
                    f"Blood {version} cached archive checksum mismatch")
            return saved
    args = ["curl", "-q", "--fail", "--location", "--silent", "--show-error", "--proto", "=https",
            "--proto-redir", "=https", "--max-filesize", str(512 * 1024**2), "--retry", "2",
            "--connect-timeout", "20", "--max-time", "600", "--output", str(path), url_for(version, target)]
    result = subprocess.run(args, capture_output=True,
                            env={k: v for k, v in os.environ.items() if k != "BA_RELEASE_TOKEN"})
    require(result.returncode == 0, f"download failed for Blood {version} (curl {result.returncode})")
    require(file_hash(path) == release["sha256"][target], f"Blood {version} archive checksum mismatch")
    return path


def _prepare(root, release, wasm):
    from .compatibility import check_release
    target, version = _platform(), release["version"]
    dest = root / (version + "-" + target)
    if dest.exists() or dest.is_symlink():
        exe, saved = _installed(root, version)
        require(saved["release"] == release, "release metadata changed for the installed SDK")
        if wasm and "wasm" not in saved["test"]["targets"]:
            result = check_release(exe, version, wasm=True)
            require(result["sha256"] == saved["test"]["sha256"] and "wasm" in result["targets"],
                    "Wasm compatibility gate failed")
            seal(dest / "receipt.json", {**saved, "test": result})
        return
    with tempfile.TemporaryDirectory(dir=root, prefix=".install-") as tmp:
        stage = Path(tmp)
        archive = _download(target, release, stage / "compiler.tar.gz")
        sdk = stage / "sdk"
        exe = _unpack(archive, sdk)
        if archive.parent == stage:
            archive.unlink()
        files = _tree(sdk)
        test = check_release(exe, version, wasm=wasm)
        name = exe.relative_to(sdk).as_posix()
        require(test["status"] == "sampled" and test["checks"] > 0 and test["version"] == version
                and test["sha256"] == files[name] and "native" in test["targets"]
                and (not wasm or "wasm" in test["targets"]) and _tree(sdk) == files,
                "compiler compatibility or integrity check failed")
        receipt = dict(platform=target, release=release, test=test, files=files, binary=name)
        seal(stage / "receipt.json", receipt, new=True)
        # Reserve the version before moving anything. Another installer cannot be overwritten.
        dest.mkdir(mode=0o700)
        os.rename(sdk, dest / "sdk")
        os.rename(stage / "receipt.json", dest / "receipt.json")


@contextmanager
def _locked(root):
    import fcntl
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    require(root.is_dir() and not root.is_symlink(), "expected a regular toolchain directory")
    with os.fdopen(os.open(root / "sync.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600), "a+b") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise Problem("another toolchain update is in progress") from exc
        yield


def _view(root, state, status, release=None):
    active = state["current"]
    info = dict(status=status, version=active, previous=state["previous"], follow=state["follow"],
                checked=state["checked"], source="managed" if active else "PATH", bundled=DEFAULT)
    if active:
        path, receipt = _installed(root, active)
        info.update(compiler=str(path), test=receipt["test"])
    if release:
        info.update(latest=release["version"], release=release["url"],
                    available=version_key(release["version"]) > version_key(active or DEFAULT))
    return info


def toolchain(action, *, follow=None, wasm=None):
    root = home()
    initial = _state(root)
    if action == "status":
        return _view(root, initial, "current" if initial["current"] else "unmanaged")
    if action == "check":
        return _view(root, initial, "checked", latest(known=initial["known"]))
    require(action in ("sync", "rollback", "pin"), "invalid compiler operation")
    _platform()
    with _locked(root):
        state = _state(root)
        require(state == initial, "toolchain selection changed, check status first")
        current = state["current"]
        if current:
            _installed(root, current)
        release = None
        if action == "sync":
            release = latest(known=state["known"])
            version = release["version"]
            require(not current or version_key(version) >= version_key(current), "refusing a compiler downgrade")
            wasm = state["wasm"] if wasm is None else wasm
            _prepare(root, release, wasm)
            next_state = dict(state, current=version, previous=current if version != current else state["previous"],
                              checked=int(time.time()), known=release, wasm=wasm,
                              follow=state["follow"] if follow is None else follow)
        elif action == "pin":
            require(current, "no managed compiler to pin")
            next_state = dict(state, follow=False)
        else:
            require(current, "no managed compiler to roll back")
            next_state = dict(state, current=state["previous"], previous=None, follow=False)
        result = _view(root, next_state, {"sync": "synced", "pin": "pinned", "rollback": "rolled_back"}[action], release)
        require(next_state["current"] is None or not next_state["wasm"] or "wasm" in result["test"]["targets"]
                or action == "rollback", "selected compiler lacks a Wasm replay")
        require(_state(root) == state, "selection changed before activation")
        seal(root / "active.json", next_state)
        require(_state(root) == next_state, "could not confirm toolchain selection")
        return result


def selected(*, refresh=True):
    """Resolve at most once per compiler-using CLI invocation. Static tools stay offline."""
    root = home()
    state = _state(root)
    if not state["current"]:
        return None
    if refresh and state["follow"] and not os.environ.get("BA_TOOLCHAIN_OFFLINE"):
        age = time.time() - state["checked"]
        if age >= _INTERVAL or age < 0:
            try:
                report = toolchain("sync")
                return Path(report["compiler"])
            except (OSError, Problem, ValueError) as exc:
                # A failed refresh is visible, and the previous bytes must still validate.
                print(f"Blood update unavailable. Keeping {state['current']}. {str(exc).splitlines()[0][:220]}",
                      file=sys.stderr)
    return _installed(root, state["current"])[0]


def describe(info):
    version = info.get("version")
    lines = [f"Active  Blood {version}" if version else "Using blood on PATH"]
    if "latest" in info:
        lines.append(f"Latest official release  {info['latest']}  {info['release']}")
    if "test" in info:
        check = info["test"]
        lines.append(f"Matched {check['checks']} compatibility cases on {', '.join(check['targets'])}.")
        lines.append("Compiler  " + info["compiler"])
    if info["follow"]:
        lines.append("Following official releases. Checks run on compiler use, at most once daily after success.")
    elif version:
        lines.append("Pinned. Use blood-anything toolchain sync --follow to check for updates on compiler use.")
    else:
        lines.append("Use blood-anything toolchain sync --follow to install and follow verified releases.")
    return "\n".join(lines)
