"""TUF updates from an explicitly selected local mirror. No network transport."""

import os
import re
import stat
import tempfile
from pathlib import Path

from tuf.api import exceptions
from tuf.ngclient import Updater, UpdaterConfig
from tuf.ngclient.fetcher import FetcherInterface

from . import maintenance, update
from .files import check, posix_file
from .native import _regular_entry, private, windows_file, worker_lock

# A synthetic origin keeps TUF's URL handling separate from filesystem paths.
ORIGIN = "https://catalog.invalid/"
ROOT = "catalog-root.json"
METADATA = re.compile(r"metadata/(?:timestamp|(?:[1-9][0-9]*\.)?(?:root|snapshot|targets))\.json")


def read_local(folder, parts, limit):
    opener = windows_file if os.name == "nt" else posix_file
    with opener(folder, parts) as fd:
        info = os.fstat(fd)
        check(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_size <= limit,
              "Недопустимый файл каталога обновлений")
        with os.fdopen(fd, "rb", closefd=False) as src:
            data = src.read(limit + 1)
        check(len(data) == info.st_size, "Файл изменился во время проверки")
        return data


class LocalMirror(FetcherInterface):
    def __init__(self, folder, name):
        check(not str(folder).startswith(("//", "\\\\")), "Выберите локальный каталог")
        _regular_entry(folder)
        check(folder.is_dir(), "Нужна папка локального каталога TUF")
        self.folder = folder.resolve(strict=True)
        self.target = re.compile(r"targets/(?:[0-9a-f]{64}\.)?" + re.escape(name))

    def _fetch(self, url):
        path = url.removeprefix(ORIGIN)
        if path == url or not (METADATA.fullmatch(path) or self.target.fullmatch(path)):
            raise exceptions.DownloadError("Unexpected local mirror path")
        try:
            data = read_local(self.folder, path.split("/"), update.LIMIT)
        except FileNotFoundError as exc:
            raise exceptions.DownloadHTTPError("Missing mirror file", 404) from exc
        return iter((data,))


def trusted_cache(base):
    cache = base / "catalog-cache"
    cache.mkdir(exist_ok=True, mode=0o700)
    check(private(cache) and cache.is_dir(), "Проверьте права на каталог метаданных TUF")
    _regular_entry(cache / "active.lock" if os.name != "nt" else base / "catalog-cache.lock")
    return cache


def resolve(cache, bootstrap, mirror, name):
    # root.json is a link managed by TUF. Trust always starts with the
    # separately provisioned root, never the mirror or that generated link.
    for role in ("timestamp.json", "snapshot.json", "targets.json", "root_history"):
        _regular_entry(cache / role)
    for entry in (cache / "root_history").glob("*"):
        check(not entry.is_symlink() and entry.is_file()
              and re.fullmatch(r"[1-9][0-9]*\.root\.json", entry.name),
              "Некорректная история доверенных ключей TUF")
    try:
        client = Updater(str(cache), ORIGIN + "metadata/", target_base_url=ORIGIN + "targets/",
                         fetcher=mirror, config=UpdaterConfig(max_delegations=0), bootstrap=bootstrap)
        client.refresh()
        info = client.get_targetinfo(name)
        check(info is not None, "В каталоге нет обновления для установленной версии")
        check(64 < info.length <= update.LIMIT and "sha256" in info.hashes,
              "Неверный размер или нет SHA-256 обновления")
        return client, info
    except (exceptions.RepositoryError, exceptions.DownloadError) as exc:
        raise ValueError("Не удалось проверить метаданные TUF. Проверьте каталог и время системы.") from exc


def install(base, folder, current, confirm, *, preview=None):
    update.version(current)
    name = f"from-{current}.update"
    mirror = LocalMirror(folder, name)
    check(not base.resolve().is_relative_to(mirror.folder),
          "Корень доверия должен храниться отдельно от каталога обновлений")
    update.publisher_key(base / "publisher.pub")
    check((base / ROOT).is_file(), "Сначала установите доверенный catalog-root.json")
    bootstrap = read_local(base, [ROOT], UpdaterConfig().root_max_length)
    with maintenance.gate(base):
        cache = trusted_cache(base)
        try:
            lease = worker_lock(cache)
        except OSError as exc:
            raise ValueError("Каталог обновлений уже проверяется") from exc
    with lease, tempfile.TemporaryDirectory(dir=base) as tmp:
        client, info = resolve(cache, bootstrap, mirror, name)
        package = Path(tmp) / "app.update"
        try:
            client.download_target(info, filepath=str(package))
        except (exceptions.RepositoryError, exceptions.DownloadError) as exc:
            raise ValueError("Пакет TUF повреждён или прочитан не полностью") from exc

        def revalidate():
            check(read_local(base, [ROOT], UpdaterConfig().root_max_length) == bootstrap,
                  "Корень доверия TUF изменился")
            _, fresh = resolve(cache, bootstrap, mirror, name)
            check(fresh == info, "Каталог изменился. Повторите проверку обновления.")

        return update.install(base, package, current, confirm, preview=preview, revalidate=revalidate)
