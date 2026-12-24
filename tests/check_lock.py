"""Resolve each supported CPython target twice without changing the audited lock."""

import argparse
import os
import re
import runpy
import subprocess
import sys
import tempfile
import tomllib
from pathlib import Path

from packaging import tags
from packaging.markers import default_environment
from packaging.pylock import PackageArchive, PackageWheel, Pylock
from packaging.requirements import Requirement

ROOT = Path(__file__).resolve().parents[1]
AUDIT = runpy.run_path(str(ROOT / "scripts/license_audit.py"))
INTEL = "x86_64-apple-darwin"
PLATFORMS = {
    "aarch64-apple-darwin": ("darwin", "arm64", 11),
    INTEL: ("darwin", "x86_64", 12),
    "x86_64-manylinux_2_34": ("linux", "x86_64", 11),
    "aarch64-manylinux_2_34": ("linux", "aarch64", 11),
    "x86_64-pc-windows-msvc": ("win32", "AMD64", 13),
}


def requirements(text, *, locked):
    result = {}
    for line in text.splitlines():
        if not line or line.startswith("#"):
            continue
        spec, *hashes = line.split(" --hash=sha256:")
        req = Requirement(spec)
        if (req.url or req.extras or req.name in result or not re.fullmatch(r"==[\d.]+", str(req.specifier))
                or bool(hashes) != locked or any(not re.fullmatch("[a-f0-9]{64}", h) for h in hashes)):
            raise ValueError(f"Unexpected requirement for {req.name}")
        result[req.name] = req, set(hashes)
    return result


def environment(platform, minor):
    system, arch, _ = PLATFORMS[platform]
    env = default_environment()
    env.update(sys_platform=system, platform_machine=arch, python_version=f"3.{minor}",
               python_full_version=f"3.{minor}.0", implementation_version=f"3.{minor}.0",
               platform_system={"darwin": "Darwin", "win32": "Windows", "linux": "Linux"}[system],
               os_name="nt" if system == "win32" else "posix")
    if system == "darwin":
        platforms = list(tags.mac_platforms((13, 0), arch))
    elif system == "linux":
        floor = 17 if arch == "aarch64" else 5
        platforms = [f"manylinux_2_{v}_{arch}" for v in range(34, floor - 1, -1)]
        for version, alias in ((17, "2014"), (12, "2010"), (5, "1")):
            if version >= floor:
                pos = platforms.index(f"manylinux_2_{version}_{arch}")
                platforms.insert(pos + 1, f"manylinux{alias}_{arch}")
    else:
        platforms = ["win_amd64"]
    abi = f"cp3{minor}"
    return env, [*tags.cpython_tags((3, minor), [abi], platforms),
                 *tags.compatible_tags((3, minor), abi, platforms)]


def verify(data, pins, platform, minor, sources):
    env, ordered = environment(platform, minor)
    expected = {n: h for n, (r, h) in pins.items() if not r.marker or r.marker.evaluate(env)}
    selection = Pylock.from_dict(data).select(environment=env, tags=ordered)
    observed = {}
    for package, artifact in selection:
        name = package.name
        if (name not in expected.keys() | sources.keys() or name in observed
                or str(pins[name][0].specifier) != f"=={package.version}"):
            raise ValueError(f"Unexpected resolution for {name}")
        kind = PackageArchive if name in sources else PackageWheel
        allowed = {sources[name]} if name in sources else expected[name]
        if not isinstance(artifact, kind) or artifact.hashes.get("sha256") not in allowed:
            raise ValueError(f"Unreviewed artifact for {name}")
        observed[name] = artifact.hashes["sha256"]
    missing = (expected.keys() | sources.keys()) - observed.keys()
    if missing:
        raise ValueError(f"Unused or missing pins: {sorted(missing)}")
    return observed


def resolve(uv, work, wheelhouse, lock, pins):
    inputs = ROOT / "requirements.in"
    for name, (req, _) in requirements(inputs.read_text(), locked=False).items():
        if name not in pins or pins[name][0] != req:
            raise ValueError(f"Direct dependency differs from the reviewed lock: {name}")
    constraints = work / "constraints.txt"
    constraints.write_text("".join(f"{r.name}{r.specifier}\n" for r, _ in pins.values()))
    sources = {n: AUDIT["pinned"](lock, n + "-source") for n in ("caio", "cryptography")}
    intel = work / "sources.in"
    lines = []
    for name, digest in sources.items():
        filename = f"{name}-{str(pins[name][0].specifier)[2:]}.tar.gz"
        url = ((wheelhouse / filename).as_uri() if wheelhouse else
               f"https://files.pythonhosted.org/packages/source/{name[0]}/{name}/{filename}")
        lines.append(f"{name} @ {url}#sha256={digest}\n")
    intel.write_text("".join(lines))
    # iroh-ffi is a Cargo build. Its archive and toolchain are checked separately.
    cmd = [uv, "pip", "compile", "--format", "pylock.toml", "--no-header", "--no-annotate",
           "--no-build", "--no-sources", "--no-config", "--no-python-downloads",
           "--keyring-provider", "disabled", "--python", sys.executable, "--constraints", constraints]
    if wheelhouse:
        cmd.extend(["--offline", "--no-index", "--find-links", wheelhouse])
    else:
        cmd.extend(["--default-index", "https://pypi.org/simple"])
    env = {k: v for k, v in os.environ.items() if k in {"PATH", "SystemRoot", "SYSTEMROOT"}}
    results = {}
    for repeat in range(2):
        env.update(HOME=str(work), UV_CACHE_DIR=str(work / f"cache-{repeat}"))
        for platform, (_, _, start) in PLATFORMS.items():
            for minor in range(start, 15):
                args = [*cmd, "--python-platform", platform, "--python-version", f"3.{minor}", inputs]
                if platform == INTEL:
                    args.append(intel)
                data = subprocess.check_output(args, cwd=work, env=env, timeout=180)
                target = platform, minor
                resolved = verify(tomllib.loads(data.decode()), pins, *target, sources if platform == INTEL else {})
                if repeat and results[target] != resolved:
                    raise ValueError(f"Different artifacts on the second pass for {target}")
                results[target] = resolved
    if set(pins) != set().union(*results.values()):
        raise ValueError("Lock contains packages unused on all supported targets")
    print(f"Verified two independent resolutions of {len(pins)} packages on {len(results)} targets.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--uv", type=Path, required=True)
    parser.add_argument("--wheelhouse", type=Path, help="Local wheels and both Intel Python source archives")
    opts = parser.parse_args()
    lock = AUDIT["check_review"](ROOT)
    uv = opts.uv.resolve(strict=True)
    tool = requirements((ROOT / "tests/requirements-build.txt").read_text(), locked=True)["uv"][0]
    if subprocess.check_output([uv, "--version"], text=True).split()[1] != str(tool.specifier)[2:]:
        raise ValueError("Install the reviewed uv version")
    with tempfile.TemporaryDirectory() as work:
        resolve(uv, Path(work), opts.wheelhouse and opts.wheelhouse.resolve(strict=True),
                lock, requirements(lock, locked=True))


if __name__ == "__main__":
    main()
