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
from .core import Problem, file_hash, key, open_seal, require, seal, within

_INTERVAL = 60 * 60
_RETRY = 60 * 60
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
    require(path.is_file(), "expected a regular toolchain selection")
    state = open_seal(path)
    fields = {"schema", "current", "previous", "follow", "wasm", "checked", "known"}
    require(isinstance(state, dict) and fields <= state.keys()
            and state["schema"] == 1 and type(state["checked"]) is int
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


def _validate(test, version, binary_hash, wasm=False):
    require(isinstance(test, dict) and test.get("status") == "sampled"
            and type(test.get("checks")) is int and test["checks"] > 0
            and test.get("version") == version and binary_hash and test.get("sha256") == binary_hash
            and test.get("targets") in (["native"], ["native", "wasm"])
            and (not wasm or "wasm" in test["targets"]), "compiler compatibility or integrity check failed")


def _installed(root, version):
    version_key(version)
    folder = root / (version + "-" + _platform())
    path = folder / "receipt.json"
    require(not folder.is_symlink() and path.is_file() and not path.is_symlink(),
            f"missing receipt for Blood {version}")
    receipt = open_seal(path)
    target = _platform()
    require(isinstance(receipt, dict) and receipt.get("platform") == target
            and isinstance(receipt.get("release"), dict) and receipt["release"].get("version") == version
            and isinstance(receipt.get("binary"), str), "incorrect toolchain receipt")
    if version in BLOOD:
        require(receipt["release"].get("sha256") == BLOOD[version], "compiler package differs from bundled pins")
    files = _tree(folder / "sdk")
    executable = within(folder / "sdk", receipt["binary"])
    require(files == receipt.get("files") and receipt["binary"] in files
            and executable.name == "blood" and os.access(executable, os.X_OK), "installed SDK changed")
    _validate(receipt.get("test"), version, files[receipt["binary"]])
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
    except (tarfile.TarError, EOFError) as exc:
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


def _prepare(root, release, wasm, current=None):
    from .compatibility import check_release
    target, version = _platform(), release["version"]
    dest = root / (version + "-" + target)
    if current or dest.exists() or dest.is_symlink():
        exe, saved = current or _installed(root, version)
        require(saved["release"] == release, "release metadata changed for the installed SDK")
        if wasm and "wasm" not in saved["test"]["targets"]:
            if current:
                # Selection was inspected before the release query. Ensure the
                # executable is still that exact file before a new probe.
                require(_installed(root, version) == current, "installed SDK changed during release lookup")
            result = check_release(exe, version, wasm=True)
            _validate(result, version, saved["test"]["sha256"], wasm=True)
            require(_installed(root, version) == (exe, saved), "installed SDK changed during the Wasm check")
            seal(dest / "receipt.json", {**saved, "test": result})
        return
    # Prefer private system scratch when we can still publish with one
    # rename. Managed workspaces sometimes restrict removing subdirectories.
    scratch = Path(tempfile.gettempdir())
    staging = scratch if scratch.stat().st_dev == root.stat().st_dev else root
    with tempfile.TemporaryDirectory(dir=staging, prefix=".install-") as tmp:
        stage = Path(tmp) / "ready"
        stage.mkdir(mode=0o700)
        archive = _download(target, release, Path(tmp) / "compiler.tar.gz")
        sdk = stage / "sdk"
        exe = _unpack(archive, sdk)
        if archive.parent == Path(tmp):
            archive.unlink()
        files = _tree(sdk)
        test = check_release(exe, version, wasm=wasm)
        name = exe.relative_to(sdk).as_posix()
        _validate(test, version, files[name], wasm)
        require(_tree(sdk) == files, "SDK changed during compatibility check")
        receipt = dict(platform=target, release=release, test=test, files=files, binary=name)
        seal(stage / "receipt.json", receipt, new=True)
        # Under the updater lock, publish SDK and receipt in one same-filesystem
        # rename. A failed selection write leaves a complete, reusable SDK.
        require(not dest.exists() and not dest.is_symlink(), "toolchain directory appeared during update")
        os.rename(stage, dest)


@contextmanager
def _locked(root, *, read_only=False, preparing=False):
    import fcntl
    path = root / ("prepare.lock" if preparing else "sync.lock")
    if read_only:
        require(path.is_file() and not path.is_symlink(), "missing or invalid toolchain lock")
    else:
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
    require(root.is_dir() and not root.is_symlink(), "expected a regular toolchain directory")
    flags = os.O_RDONLY if read_only else os.O_CREAT | os.O_RDWR
    with os.fdopen(os.open(path, flags | os.O_NOFOLLOW, 0o600), "rb" if read_only else "a+b") as lock:
        try:
            mode = fcntl.LOCK_SH if read_only else fcntl.LOCK_EX
            fcntl.flock(lock, mode | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise Problem("another toolchain update is in progress") from exc
        yield


def _view(root, state, status, release=None):
    active = state["current"]
    info = dict(status=status, version=active, previous=state["previous"], follow=state["follow"],
                checked=state["checked"], source="managed" if active else "PATH", bundled=DEFAULT)
    if active:
        path, receipt = _installed(root, active)
        if release and status == "synced":
            require(receipt["release"] == release, "compiler release changed before activation")
            require(not state["wasm"] or "wasm" in receipt["test"]["targets"], "missing Wasm verification")
        info.update(compiler=str(path), test=receipt["test"])
    if release:
        info.update(latest=release["version"], release=release["url"],
                    available=active is None or version_key(release["version"]) > version_key(active))
    return info


def _activate(root, state, updated, status, release=None, *, expected_sha=None):
    result = _view(root, updated, status, release)
    if expected_sha:
        require(result["test"]["sha256"] == expected_sha, "candidate changed during project replay")
    if status == "synced" and state["current"] and state["current"] != updated["current"]:
        _installed(root, state["current"])  # The rollback destination must still work.
    require(_state(root) == state, "selection changed before activation")
    seal(root / "active.json", updated)
    require(_state(root) == updated, "could not confirm toolchain selection")
    return result


def _pending(root, state):
    """Only the selection that discovered a candidate can finish its replay."""
    path = root / "replay.json"
    require(not path.is_symlink(), "refusing a symlinked compiler replay")
    if path.exists():
        require(path.is_file(), "expected a regular compiler replay")
        saved = open_seal(path)
        require(isinstance(saved, dict) and isinstance(saved.get("release"), dict)
                and isinstance(saved.get("project"), str) and isinstance(saved.get("sha256"), str)
                and saved.get("operation") in ("verify", "bench", "go --accelerate")
                and isinstance(saved.get("selection"), str), "invalid compiler replay")
        if saved["selection"] == key(state):
            require(version_key(saved["release"].get("version")) > version_key(state["current"]),
                    "invalid compiler replay version")
            return saved


class UpgradeTrial:
    """Stage an automatically discovered SDK until a project replay succeeds."""

    def __init__(self, project, operation="verify"):
        self.operation = operation
        self.project = key([operation, str(project.resolve())])
        self.event = None

    def bind(self, *inputs):
        self.project = key([self.project, *inputs])

    def stage(self, root, state, updated, pending=None):
        release = updated["known"]
        info = _view(root, updated, "synced", release)
        digest = info["test"]["sha256"]
        if pending:
            require(pending["sha256"] == digest, "candidate changed since the last replay")
        # A crash, failed port or concurrent watch must leave the old SDK
        # active. Only the most recent attempt on this project can commit.
        self.record = dict(selection=key(state), project=self.project, operation=self.operation,
                           release=release, sha256=digest, started=time.time_ns())
        seal(root / "replay.json", self.record)
        self.root, self.state, self.updated = root, state, updated
        self.event = dict(previous=state["current"], candidate=updated["current"], status="not_activated")
        return info

    def resume(self, root, state, pending):
        with _locked(root):
            require(_state(root) == state and _pending(root, state) == pending,
                    "compiler selection or pending replay changed, retry verification")
            release = pending["release"]
            updated = dict(state, current=release["version"], previous=state["current"],
                           known=release, checked=int(time.time()))
            return Path(self.stage(root, state, updated, pending)["compiler"])

    def finish(self, result):
        if not self.event or self.event["status"] != "not_activated" or result.get("partial") or result.get("missing"):
            return
        if result.get("status") != "sampled" and not (
                result.get("status") in ("prepared", "kept") and result.get("benchmark")):
            return
        compiler = result.get("compiler") or (result.get("build") or {}).get("compiler")
        require(compiler and compiler["sha256"] == self.record["sha256"], "replay used a different compiler")
        with _locked(self.root):
            if (home() != self.root or _state(self.root) != self.state
                    or _pending(self.root, self.state) != self.record):
                self.event["status"] = "superseded"
                return
            _activate(self.root, self.state, self.updated, "synced", self.updated["known"],
                      expected_sha=self.record["sha256"])
            self.event["status"] = "activated"


def _sync(root, state, follow=None, wasm=None, *, release=None, trial=None):
    automatic = release is not None

    def recheck():
        require(home() == root and _state(root) == state, "toolchain selection changed, check status first")
        if automatic:
            require(not _pending(root, state), "Project replay pending. Rerun the original verification.")

    # Serialize expensive work separately. A pin or rollback can take
    # effect during a download or compatibility probe.
    with _locked(root, preparing=True):
        recheck()
        current = state["current"]
        installed = _installed(root, current) if current else None
        if release is None:
            release = latest(known=state["known"])
            recheck()
        version = release["version"]
        require(not current or version_key(version) >= version_key(current), "refusing a compiler downgrade")
        wasm = state["wasm"] if wasm is None else wasm
        _prepare(root, release, wasm, installed if version == current else None)
        with _locked(root):
            recheck()
            updated = dict(state, current=version, previous=current if version != current else state["previous"],
                           checked=int(time.time()), known=release, wasm=wasm,
                           follow=state["follow"] if follow is None else follow)
            if trial is not None and version != current:
                return trial.stage(root, state, updated)
            return _activate(root, state, updated, "synced", release)


def toolchain(action, *, follow=None, wasm=None):
    require(all(v is None or type(v) is bool for v in (follow, wasm)), "invalid toolchain options")
    root = home()
    initial = _state(root)
    if action == "status":
        info = _view(root, initial, "current" if initial["current"] else "unmanaged")
        if initial["follow"] and (pending := _pending(root, initial)):
            info.update(pending_replay=pending["release"]["version"], requires=pending["operation"])
        return info
    if action == "check":
        return _view(root, initial, "checked", latest(known=initial["known"]))
    require(action in ("sync", "rollback", "pin"), "invalid compiler operation")
    _platform()
    if action == "sync":
        return _sync(root, initial, follow, wasm)
    with _locked(root):
        state = _state(root)
        require(state == initial, "toolchain selection changed, check status first")
        if action == "pin":
            require(state["current"], "no managed compiler to pin")
            return _activate(root, state, dict(state, follow=False), "pinned")
        require(state["current"], "no managed compiler to roll back")
        # Verify the destination. A damaged active SDK must not block recovery.
        updated = dict(state, current=state["previous"], previous=None, follow=False)
        return _activate(root, state, updated, "rolled_back")


def _due(root, state):
    now = time.time()
    if 0 <= now - state["checked"] < _INTERVAL:
        return False
    retry = root / "retry.json"
    require(not retry.is_symlink(), "refusing a symlinked toolchain retry record")
    if retry.exists():
        require(retry.is_file(), "expected a regular toolchain retry record")
        last = open_seal(retry)
        require(isinstance(last, dict) and set(last) == {"selection", "attempted"}
                and type(last["attempted"]) is int, "invalid retry record")
        if last.get("selection") == key(state) and 0 <= now - last["attempted"] < _RETRY:
            return False
    return True


def _refresh(root, state, trial=None):
    with _locked(root):
        if _state(root) != state or _pending(root, state) or not _due(root, state):
            return
    # A slow metadata request cannot prevent the user from pinning or
    # rolling back. Resolve conflicts only after reacquiring the lock.
    try:
        release = latest(known=state["known"])
        with _locked(root):
            if _state(root) != state or _pending(root, state) or not _due(root, state):
                return
        return _sync(root, state, release=release, trial=trial)
    except (OSError, Problem, ValueError):
        with _locked(root):
            if _state(root) == state and not _pending(root, state):
                seal(root / "retry.json", dict(selection=key(state), attempted=int(time.time())))
        raise


def selected(*, refresh=True, trial=None):
    """Resolve at most once per compiler-using CLI invocation. Static tools stay offline."""
    root = home()
    state = _state(root)
    if not state["current"]:
        return None
    warning = None
    if refresh and state["follow"] and not os.environ.get("BA_TOOLCHAIN_OFFLINE"):
        try:
            if not _pending(root, state) and _due(root, state):
                if report := _refresh(root, state, trial):
                    return Path(report["compiler"])
        except (OSError, Problem, ValueError) as exc:
            warning = (str(exc).splitlines() or ["update failed"])[0][:220]
        # A concurrent verification may have staged an update during lookup.
        # Never substitute the old compiler for a pending project replay.
        state = _state(root)
        if not state["current"]:
            return None
        if trial and state["follow"] and (pending := _pending(root, state)):
            if pending["project"] == trial.project:
                return trial.resume(root, state, pending)
            trial.event = dict(previous=state["current"], candidate=pending["release"]["version"],
                               status="pending", requires=pending["operation"])
    path = _installed(root, state["current"])[0]
    if warning:
        print(f"Blood update unavailable. Keeping {state['current']}. {warning}", file=sys.stderr)
    return path


def previous_compiler(current: Path) -> Path:
    """Resolve an upgrade pair without refreshing or changing either SDK."""
    root = home()
    state = _state(root)
    active, prior = state["current"], state["previous"]
    require(active, "--against previous requires an active managed Blood compiler")
    require(prior and version_key(prior) < version_key(active),
            "no previous managed compiler. Use --against with an explicit compiler path.")
    with _locked(root, read_only=True):
        path, receipt = _installed(root, active)
        require(path == current and receipt["release"] == state["known"],
                "current compiler differs from the managed selection")
        previous, saved = _installed(root, prior)
        require(saved["test"]["sha256"] != receipt["test"]["sha256"], "the two compiler binaries are identical")
        require(home() == root and _state(root) == state, "toolchain selection changed during lookup")
        return previous


def watch(*, interval=900):
    """Poll official releases while this process is open. Never unpin a selection."""
    from .blood_releases import ReleaseFeed

    require(type(interval) is int and 300 <= interval <= 86400,
            "choose a release check interval of 300..86400 seconds")
    require(not os.getenv("BA_TOOLCHAIN_OFFLINE"), "offline mode is enabled, skipping the release watch")
    root = home()
    initial = _state(root)
    require(initial["current"] and initial["follow"],
            "enable managed updates first with blood-anything toolchain sync --follow")
    _installed(root, initial["current"])
    feed = ReleaseFeed()
    while True:
        state = _state(root)
        if not state["current"] or not state["follow"]:
            yield dict(status="paused", version=state["current"], follow=False)
            return
        delay = interval
        try:
            waiting = "Project replay pending. Rerun the original verification."
            require(not _pending(root, state), waiting)
            # Network waits must not block a local pin or rollback.
            release = feed.poll(known=state["known"])
            if _state(root) != state:
                continue
            if release is None:
                # A conditional response only confirms the upstream release.
                # It says nothing about bytes that changed on this machine.
                _installed(root, state["current"])
                if _state(root) != state:
                    continue
                info = dict(status="unchanged", version=state["current"], follow=True)
            else:
                info = _sync(root, state, release=release)
                info["status"] = "updated"
        except (OSError, Problem, ValueError) as exc:
            live = _state(root)
            if live != state:
                continue
            # Only promise a fallback if the previous SDK is actually usable.
            _installed(root, live["current"])
            delay = max(interval, _RETRY, getattr(exc, "retry_after", 0))
            reason = str(exc).splitlines() or ["update failed"]
            info = dict(status="deferred", version=state["current"], follow=True, reason=reason[0][:220])
        yield dict(info, upstream="https://github.com/anomalyco/blood/releases",
                   polled=int(time.time()), next_check_seconds=delay)
        time.sleep(delay)


def describe_event(info):
    if info["status"] == "paused":
        return "Release watch stopped. Automatic updates are paused."
    if info["status"] == "updated":
        message = describe(info)
    elif info["status"] == "deferred":
        message = f"Update deferred. Keeping Blood {info['version']}. {info['reason']}"
    else:
        message = f"Blood {info['version']} is current on anomalyco/blood."
    return message + f" Next check in {info['next_check_seconds']}s. Ctrl-C stops this watch."


def describe(info):
    version = info.get("version")
    lines = [f"Active  Blood {version}" if version else "No managed compiler. Use doctor to check PATH."]
    if "latest" in info:
        lines.append(f"Latest official release  {info['latest']}  {info['release']}")
    if "test" in info:
        check = info["test"]
        lines.append(f"Matched {check['checks']} compatibility cases on {', '.join(check['targets'])}.")
        lines.append("Compiler  " + info["compiler"])
    if info.get("previous"):
        lines.append(f"Compare a trusted plan with Blood {info['previous']} using blood-anything verify --against previous.")
    if info.get("pending_replay"):
        lines.append(f"Blood {info['pending_replay']} is waiting. Repeat the original {info['requires']} run.")
    elif info["follow"]:
        lines.append("Following anomalyco/blood. Compiler use checks hourly. Use blood-anything toolchain watch for live checks.")
    elif version:
        lines.append("Pinned. Use blood-anything toolchain sync --follow to check for updates on compiler use.")
    else:
        lines.append("Use blood-anything toolchain sync --follow to install and follow verified releases.")
    return "\n".join(lines)
