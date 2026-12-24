"""Offline pilot on the native dashboard. Only the developer invokes GNU msgfmt."""

import argparse
import ast
import gettext
import json
import runpy
import subprocess
import tempfile
from pathlib import Path
from string import Formatter

ROOT = Path(__file__).resolve().parents[1] / "plugins/codex-pair/src/codex_pair"


def dictionary():
    source = ast.parse((ROOT / "screens.py").read_text(encoding="utf-8"))
    labels = set()
    for node in ast.walk(source):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "tr":
            # Never include dynamic data, including message bodies or custom role names.
            labels.add(ast.literal_eval(node.args[0]))
    english = runpy.run_path(str(ROOT / "language.py"))["ENGLISH"]
    return {key: english[key] for key in sorted(labels)}


def fields(text):
    return sorted(item[1:] for item in Formatter().parse(text) if item[1] is not None)


def compare(msgfmt):
    entries = dictionary()
    with tempfile.TemporaryDirectory() as work:
        for language in ("ru", "en"):
            lines = [
                'msgid ""', 'msgstr ""', '"Content-Type: text/plain; charset=UTF-8\\n"',
                f'"Language: {language}\\n"',
            ]
            for key, translation in entries.items():
                value = key if language == "ru" else translation
                lines.extend([
                    "", "#, python-brace-format",
                    "msgid " + json.dumps(key, ensure_ascii=False),
                    "msgstr " + json.dumps(value, ensure_ascii=False),
                ])
            po = Path(work) / f"{language}.po"
            mo = po.with_suffix(".mo")
            po.write_text("\n".join(lines) + "\n", encoding="utf-8")
            subprocess.run(
                [str(msgfmt), "--check-format", "-o", str(mo), str(po)],
                cwd=work, check=True, timeout=30,
            )
            with mo.open("rb") as source:
                catalogue = gettext.GNUTranslations(source)
            for key, value in entries.items():
                expected = key if language == "ru" else value
                result = catalogue.gettext(key)
                if result != expected or fields(result) != fields(key):
                    raise ValueError(f"{language} translation mismatch")
            print(f"{language} · {len(entries)} labels and placeholders match")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--msgfmt", required=True, type=Path, help="Local GNU msgfmt executable")
    compare(parser.parse_args().msgfmt.resolve(strict=True))
