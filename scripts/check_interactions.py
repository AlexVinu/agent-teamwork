"""Run the offline interaction matrix, reporting test IDs and timings only."""

import argparse
import asyncio
import json
import os
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
GROUPS = {
    "fastmcp": ("mcp", "interactions", "desktop_chat"),
    "providers": ("agents", "gemini", "model_cli", "inference"),
    "network": ("network_processes", "device_check"),
    "team": ("team", "panel"),
    "safety": ("consent", "privacy", "vault", "quarantine", "transfer"),
    "git": ("git",),
}
EXCLUDED = ["live_cloud_accounts", "public_network", "native_keyring", "second_device"]


class Results(unittest.TestResult):
    def __init__(self):
        super().__init__()
        self.records = []

    def startTest(self, test):
        super().startTest(test)
        self.started = time.monotonic()
        self.previous = (len(self.failures) + len(self.errors), len(self.skipped))

    def stopTest(self, test):
        errors, skipped = self.previous
        status = (
            "failed"
            if len(self.failures) + len(self.errors) > errors
            else "skipped"
            if len(self.skipped) > skipped
            else "passed"
        )
        self.records.append(
            {
                "id": test.id(),
                "status": status,
                "seconds": round(time.monotonic() - self.started, 3),
            }
        )
        super().stopTest(test)


def group_result(modules):
    result = Results()
    suite = unittest.TestLoader().loadTestsFromNames(
        ["test_" + name for name in modules]
    )
    suite.run(result)
    return {
        "ok": result.wasSuccessful() and result.testsRun > 0,
        "passed": sum(case["status"] == "passed" for case in result.records),
        "skipped": len(result.skipped),
        "failed": len(result.failures) + len(result.errors),
        "seconds": round(sum(case["seconds"] for case in result.records), 2),
        "tests": result.records,
    }


def run(groups, load=False):
    data = {"scope": "offline", "excluded": EXCLUDED, "groups": {}, "load": []}
    with (
        tempfile.TemporaryDirectory() as home,
        patch.dict(
            os.environ,
            HOME=home,
            USERPROFILE=home,
            CODEX_HOME=str(Path(home) / "codex"),
            FASTMCP_ENV_FILE=os.devnull,
            FASTMCP_TELEMETRY_MODE="off",
            FASTMCP_LOG_ENABLED="false",
            TEAMWORK_CI_KEYRING_TEST="0",
        ),
        open(os.devnull, "w") as quiet,
        redirect_stdout(quiet),
        redirect_stderr(quiet),
    ):
        for name in groups:
            data["groups"][name] = group_result(GROUPS[name])
        data["ok"] = all(r["ok"] for r in data["groups"].values())
        if load:
            from bench_delivery import measure

            for workers, rounds in ((2, 10), (8, 8), (16, 6)):
                try:
                    data["load"].append(asyncio.run(measure(workers, rounds)))
                except Exception as exc:  # noqa: BLE001 - report the type, never paths or payloads
                    data["load"].append(
                        {
                            "workers": workers,
                            "failed": True,
                            "error": type(exc).__name__,
                        }
                    )
                    data["ok"] = False
    return data


def main():
    parser = argparse.ArgumentParser(
        description="Локальные тесты командной работы без облачных аккаунтов"
    )
    parser.add_argument(
        "--group",
        choices=list(GROUPS),
        action="append",
        help="Группа проверок. По умолчанию все",
    )
    parser.add_argument("--json", action="store_true", help="Обезличенный отчёт в JSON")
    parser.add_argument(
        "--load",
        action="store_true",
        help="Добавить замеры очереди для 2, 8 и 16 исполнителей",
    )
    args = parser.parse_args()
    sys.path[:0] = [str(ROOT / "tests"), str(ROOT / "plugins/codex-pair/src")]
    data = run(dict.fromkeys(args.group or GROUPS), args.load)
    if args.json:
        print(json.dumps(data, ensure_ascii=False, indent=2))
    else:
        print(
            "Локальная проверка. Внешние сети, облачные аккаунты и второе устройство не используются."
        )
        for name, result in data["groups"].items():
            print(
                f"{name:<12}  успешно {result['passed']:3}  ошибок {result['failed']:2}  "
                f"пропущено {result['skipped']:2}  {result['seconds']:.2f} с"
            )
            for case in result["tests"]:
                if case["status"] != "passed":
                    print("  ", case["status"], case["id"])
        for row in data["load"]:
            print(json.dumps(row))
    return 0 if data["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
