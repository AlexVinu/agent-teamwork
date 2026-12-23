#!/bin/sh
# Use a private, versioned interpreter if system Python lacks venv/ensurepip.
set -eu
umask 077
here=$(CDPATH= cd -- "$(dirname "$0")" && pwd)
base="$HOME/.local/share/codex-teamwork"
minimum=11
case "$(uname -s)-$(uname -m)" in
  Darwin-arm64) target=aarch64-apple-darwin ;;
  Darwin-x86_64) target=x86_64-apple-darwin; minimum=12 ;;
  Linux-aarch64) target=aarch64-unknown-linux-gnu ;;
  Linux-x86_64) target=x86_64-unknown-linux-gnu ;;
  *) echo 'Неподдерживаемая платформа' >&2; exit 1 ;;
esac
usable() {
  "$1" -IB -c 'import ensurepip,sqlite3,ssl,sys,venv
if sys.argv[2] in ("wizard", "graphical"):
    import tkinter
    tkinter.Tcl()
assert sys.implementation.name=="cpython" and (3,int(sys.argv[1]))<=sys.version_info[:2]<=(3,14)
assert getattr(sys,"_is_gil_enabled",lambda:True)() and sys.maxsize>2**32
assert ensurepip.version()' "$minimum" "$mode" >/dev/null 2>&1
}
mode="$*"
dest="$base/cpython-3.13.18-$target"
if usable "$dest/bin/python3"; then
  exec "$dest/bin/python3" -IB "$here/install.py" "$@"
fi
if [ "${TEAMWORK_PRIVATE_PYTHON:-0}" != 1 ] && command -v python3 >/dev/null && usable python3; then
  exec python3 -IB "$here/install.py" "$@"
fi
echo 'Загрузка отдельного Python 3.13 для Agent Teamwork…' >&2
mkdir -p "$base"
tmp=$(mktemp -d "$base/.download.XXXXXX")
trap 'rm -rf "$tmp"' EXIT
url="https://releases.astral.sh/github/python-build-standalone/releases/download/20261215/cpython-3.13.18%2B20261215-$target-install_only_stripped.tar.gz"
if command -v curl >/dev/null; then
  curl -fsSL --proto '=https' --proto-redir '=https' --max-time 300 --retry 2 "$url" -o "$tmp/python.tgz"
else
  wget --https-only -T 120 -t 3 -O "$tmp/python.tgz" "$url"
fi
expected=$(sed -n "s/^# python-$target --hash=sha256://p" "$here/../requirements.txt")
if command -v sha256sum >/dev/null; then
  digest=$(sha256sum "$tmp/python.tgz")
else
  digest=$(shasum -a 256 "$tmp/python.tgz")
fi
[ "${#expected}" = 64 ] && [ "${digest%% *}" = "$expected" ] || {
  echo 'Контрольная сумма Python не совпадает' >&2; exit 1;
}
tar -xzf "$tmp/python.tgz" -C "$tmp"
usable "$tmp/python/bin/python3"
if [ -e "$dest" ]; then
  echo 'Установленная копия Python повреждена. Проверьте каталог установки.' >&2
  exit 1
fi
mv "$tmp/python" "$dest"
"$dest/bin/python3" -IB "$here/install.py" "$@"
