"""Run one local Blender job with a fixed script and no inherited credentials."""

import asyncio
import os
import stat
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path

from . import blender_spec, cli_process, maintenance
from .files import check

LIMIT = 8 * 1024 * 1024
MISSING = "Выберите установленный Blender 4.2 или новее вне проекта"
CHANGED = "Программа Blender изменилась. Остановите связь и проверьте программу заново"
MAC = r"""(version 1)
(deny default)
(allow process-exec (literal (param "BIN")))
(allow file-map-executable (subpath (param "APP")) (subpath "/usr/lib") (subpath "/System/Library") (subpath "/Library/Apple"))
(allow file-read-metadata (path-ancestors (param "APP")) (path-ancestors (param "WORK")))
(allow file-read* (literal "/") (subpath (param "APP")) (subpath (param "WORK"))
    (subpath "/System/Library") (subpath "/usr/lib") (subpath "/Library/Apple")
    (subpath "/private/var/db/dyld") (subpath "/private/var/db/timezone")
    (literal "/dev/null") (literal "/dev/random") (literal "/dev/urandom")
    (literal "/private/etc/localtime"))
(allow file-write* (subpath (param "WORK")) (literal "/dev/null"))
(allow sysctl-read)
(deny file-read* (regex #"\.pyc$"))
(deny network*)"""


def candidates():
    """Only conventional locations. Never search the working directory or PATH."""
    if sys.platform == "darwin":
        yield Path("/Applications/Blender.app")
        yield Path.home() / "Library/Application Support/Steam/steamapps/common/Blender/Blender.app"
    elif os.name == "nt":
        for key in ("ProgramFiles", "ProgramFiles(x86)"):
            path = Path(os.environ.get(key, ""))
            if path.is_absolute():
                yield from sorted((path / "Blender Foundation").glob("Blender */blender.exe"), reverse=True)
                yield path / "Steam/steamapps/common/Blender/blender.exe"
    else:
        yield Path("/usr/bin/blender")
        yield Path("/usr/local/bin/blender")
        yield Path.home() / ".local/share/Steam/steamapps/common/Blender/blender"


def executable(value):
    path = Path(value)
    check(path.is_absolute(), MISSING)
    if sys.platform == "darwin" and path.suffix.casefold() == ".app":
        path = path / "Contents/MacOS/Blender"
    actual = path.resolve(strict=True)
    name = "blender.exe" if os.name == "nt" else "blender"
    check(actual.name.casefold() == name and actual.is_file() and os.access(actual, os.X_OK), MISSING)
    if sys.platform == "darwin":
        check(actual.parents[2].suffix == ".app" and actual.parts[-3:-1] == ("Contents", "MacOS")
              and Path("/usr/bin/sandbox-exec").is_file(), MISSING)
    return actual


def find():
    for path in candidates():
        try:
            return str(executable(path))
        except (ValueError, OSError):
            continue
    return ""


def marker(program):
    info = program.stat()
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def command(program, workspace):
    args = []
    if sys.platform == "darwin":
        args = ["/usr/bin/sandbox-exec", "-D", f"BIN={program}", "-D", f"APP={program.parents[2]}",
                "-D", f"WORK={workspace}", "-p", MAC]
    return [*args, str(program), "--background", "--factory-startup", "--disable-autoexec", "--offline-mode",
            "--disable-crash-handler", "--threads", "2", "--python-exit-code", "23",
            "--python", str(workspace / "build.py")]


def environment(workspace):
    root = str(workspace)
    env = dict(HOME=root, USERPROFILE=root, TMPDIR=root, TEMP=root, TMP=root,
               BLENDER_USER_RESOURCES=str(workspace / "resources"), PYTHONDONTWRITEBYTECODE="1")
    if os.name == "nt":
        for name in ("SystemRoot", "WINDIR"):
            if name in os.environ:
                env[name] = os.environ[name]
        env.update(APPDATA=root, LOCALAPPDATA=root, PATH=os.path.join(env["SystemRoot"], "System32"))
    else:
        env.update(PATH="/usr/bin:/bin", XDG_CONFIG_HOME=root, XDG_CACHE_HOME=root, XDG_DATA_HOME=root)
    return env


def read_output(path, remaining):
    info = path.lstat()
    check(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and 0 < info.st_size <= remaining,
          "Результат Blender превышает лимит или содержит ссылку")
    with path.open("rb") as stream:
        raw = stream.read(remaining + 1)
    check(len(raw) == info.st_size, CHANGED)
    return raw


@dataclass(frozen=True)
class Program:
    path: Path
    stamp: tuple

    @classmethod
    def select(cls, value, root):
        path = executable(value)
        check(not path.is_relative_to(Path(root).resolve()), MISSING)
        return cls(path, marker(path))

    def verify(self):
        check(self.path.resolve(strict=True) == self.path and marker(self.path) == self.stamp, CHANGED)

    async def build(self, raw, *, key=None):
        data = blender_spec.parse(raw, key=key)
        self.verify()
        with tempfile.TemporaryDirectory(prefix="teamwork-geometry-") as directory:
            workspace = Path(directory).resolve(strict=True)
            (workspace / "geometry.json").write_bytes(data)
            # Blender's Python sees only our script and the validated numbers and enums.
            script = Path(__file__).with_name("blender_scene.py")
            check(script.is_file() and not script.is_symlink(), CHANGED)
            (workspace / "build.py").write_bytes(script.read_bytes())
            maintenance.ready()
            async with asyncio.timeout(90):
                async with cli_process.child(*command(self.path, workspace), cwd=workspace,
                                             env=environment(workspace), capture=False) as proc:
                    await cli_process.exchange(proc)
            self.verify()
            blend = read_output(workspace / "model.blend", LIMIT)
            glb = read_output(workspace / "model.glb", LIMIT - len(blend))
            for path in (workspace, Path.home(), self.path.parent):
                for name in {os.fsencode(path), path.as_posix().encode()}:
                    if len(name) > 4:
                        check(name not in blend and name not in glb, "В модели обнаружен локальный путь")
            return blend, glb
