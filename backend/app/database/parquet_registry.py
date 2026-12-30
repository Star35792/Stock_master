"""Sealed catalog of existing files. Physical blocks never imply eligibility for research."""

from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path

from app.database import (
    incremental_files,
    lake_binding as lake,
    market_history,
    release_members,
    sealed_lake as seal,
)

ROOT = Path("shared_lake/v5files")
READY = "f83bb7371023896369b93b869a0c4aa4c6bcdd724e129526bb2da00e9baec7cb"
RECEIPT = "shared-v5files-transition.json"
HOLD = ".retiring-v5files"
FAILED = "20261118-093751-csi300-repair"
ROTATING = ("adjustment-factors.parquet", "daily-k-10d.parquet")
BOUNDED = ("bounded-20261222", "bounded-20261226")
_opening = ContextVar("warm_open_bindings", default=None)


@contextmanager
def opening():
    """Share a verified file set within one synchronous open or locked audit."""
    token = _opening.set({})
    try:
        yield
    finally:
        _opening.reset(token)


def protected_cache(folder: Path):
    """Guard custom cache paths, including aliases resolving into adopted evidence."""
    path = folder.resolve()
    if len(path.parents) < 3:
        return False
    data = path.parents[1]
    return (path == path.parents[2] / ROOT / "seeds"
            or (any(path == data / "hithink_dumps" / key for key in BOUNDED)
                and ((data / ROOT).exists() or (data / RECEIPT).exists())))


def receipt(data):
    root = data / ROOT
    marker = root / "READY.json"
    if not (marker.exists() or marker.is_symlink() or (data / RECEIPT).exists()):
        if (data / incremental_files.ROOT / incremental_files.INDEX).exists():
            raise ValueError("missing parent of registered increments")
        return None
    info = seal.read(root, READY)
    if (info["parent"] != release_members.READY or info["raw"] != market_history.READY
            or info["snapshot"] != 1):
        raise ValueError("unexpected file registry generation")
    return info


def verify(data, info, key):
    folder = data / "warm/exported" / key
    item = info["layers"][key]
    seal.verify_layer(folder, item, archived=False)
    paths = []
    for name, (size, digest) in sorted(item["files"].items()):
        path = folder / name
        lake.verify(path, digest, size)
        owner = info["aliases"].get(path.relative_to(data).as_posix())
        if owner and not path.samefile(data / owner):
            raise ValueError(f"detached release partition: {path}")
        paths.append(path.as_posix())
    return paths


def check_tag(data, tag, *, info=None):
    info = info or receipt(data)
    if not info:
        return
    if tag not in info["releases"]:
        # Case, trailing dots and 8.3 names can address the very same release on Windows.
        path = data / "warm/exported" / tag
        if (tag.rstrip(" .").casefold() in {name.casefold() for name in info["releases"]}
                or (path.exists() and path.resolve().name != tag)):
            raise ValueError(f"noncanonical warm release tag: {tag}")
        return incremental_files.checked_summary(data, tag)
    else:
        if tag == FAILED:
            raise ValueError("quarantined repair cannot supply a release")
        lake.verify(data / "warm/exported" / tag / "export_summary.json", info["releases"][tag])


def registered(folder):
    folder = folder.absolute()
    cache = _opening.get()
    # String keys keep Windows aliases distinct until canonical validation.
    if cache is not None and str(folder) in cache:
        return cache[str(folder)]
    paths = _registered(folder)
    if paths and cache is not None:
        cache[str(folder)] = paths
    return paths


def _registered(folder):
    if len(folder.parents) < 5 or folder.parents[2] != folder.parents[4] / "warm/exported":
        return None
    data = folder.parents[4]
    info = receipt(data)
    key = "/".join(folder.parts[-3:])
    if not info:
        return None
    tag = folder.parents[1].name
    increment = check_tag(data, tag, info=info)
    if increment:
        return incremental_files.files(folder, increment)
    if key not in info["layers"]:
        if tag in info["releases"] and next(folder.rglob("*.parquet"), None) is not None:
            raise ValueError(f"unexpected unregistered table in a sealed release: {key}")
        return None
    return verify(data, info, key)


def inventory(folder):
    folder = folder.absolute()
    if not registered(folder):
        return None
    key = "/".join(folder.parts[-3:])
    layer = receipt(folder.parents[4])["layers"].get(key)
    if layer:
        return sorted((name, size) for name, (size, _) in layer["files"].items())
    return None


def active(data: Path):
    data = data.absolute()
    info = receipt(data)
    if info:
        for tag, sha in info["releases"].items():
            path = data / "warm/exported" / tag
            lake.verify(path / "export_summary.json", sha)
            for file in path.rglob("*.parquet"):
                if "/".join(file.relative_to(path.parent).parts[:3]) not in info["layers"]:
                    raise ValueError("unexpected unregistered historical file")
        for key in info["layers"]:
            verify(data, info, key)
        for name, (size, sha) in info["archives"].items():
            lake.verify(data / name, sha, size)
        return READY
    return None


def retained(data):
    data = data.absolute()
    if not active(data):
        return []
    return sorted([*receipt(data)["releases"], *incremental_files.retained(data)])
