"""Run one pair through both stages with a real, unauthenticated CLI and local API."""

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

TESTS = Path(__file__).resolve().parent
sys.path[:0] = [str(TESTS), str(TESTS.parent / "plugins/codex-pair/src")]

import headless_clients
import test_device_check
from codex_pair import account, maintenance
from codex_pair import code_trial as code
from codex_pair import device_check as trial

FIX = '{"order":"sorted(spans)","left":"max(start, right)","stop":"min(end,limit)","right":"stop"}'
MUTATION = '{"condition":"xs[mid] <= x","xs":[0],"x":0,"expected":0}'
REVIEW = '{"condition":"xs[mid] < x","xs":[0,0],"x":0,"expected":0}'


class RealGuest(test_device_check.DeviceCheck):
    async def paired(self, attempts, decision, approved):
        agent = trial.GuestAgent(self.home, "fixture")
        agent.identity = AsyncMock(return_value="fixture")
        self.guest.agent = agent
        # The test harness counts attempts while the real CLI does all I/O.
        self.assertIs(account.solve, self.solve)
        self.solve.side_effect = self.real_call
        requests = [({"text": text}, result) for text, result in trial.CASES[:attempts]]
        requests[0][0]["file"] = {"content": trial.CONTENT, "name": trial.INPUT}
        requests.extend(
            [
                ({"text": code.FIX}, FIX),
                ({"text": code.MUTATE}, MUTATION),
                ({"text": code.review(code.FAULTS[0])}, REVIEW),
            ][:approved]
        )
        with headless_clients.offline_client(
            "codex", self.home, fixtures=requests
        ) as processes:
            events = "\n".join(
                await self.exercise(attempts, series=True, reply=decision, timeout=180)
            )
            expected = attempts + approved
            self.assertEqual(len(processes), expected)
            self.assertTrue(all(proc.returncode == 0 for proc in processes))
            self.assertEqual(len({proc.pid for proc in processes}), expected)
            self.assertEqual(
                sum(r["event"] == "model_allowed" for r in self.guest.audit()), expected
            )
            self.assertEqual(events.count("Задание с кодом "), approved)
            for i in range(attempts):
                self.assertIn(f"Тест {i + 1} · correct", events)
            self.assertEqual(events.count("По P2P поступило предложение"), 1)
            if approved:
                self.assertLess(
                    events.index("Получено согласие"), events.index("Задание с кодом 1")
                )
                self.assertIn("3255/3255", events)
            else:
                self.assertIn("Нет согласия гостя", events)
                self.assertNotIn("Получено согласие", events)
            if approved == 3:
                self.assertIn("15444/15444", events)
                self.assertIn("correct · xs[mid] <= x · xs=[0, 0]", events)

    async def full(self):
        await self.paired(3, "yes 3", 3)

    async def partial(self):
        await self.paired(1, "yes 1", 1)

    async def declined(self):
        await self.paired(1, "no", 0)


if __name__ == "__main__":
    if not __debug__ or sys.argv[1:]:
        raise SystemExit("Use the standard unoptimized interpreter without arguments")
    with tempfile.TemporaryDirectory() as raw:
        root = Path(raw).resolve()
        os.environ.update(
            HOME=str(root), USERPROFILE=str(root), CODEX_HOME=str(root / "ordinary")
        )
        (root / "ordinary").mkdir(mode=0o700)
        (root / "ordinary" / "AGENTS.md").write_text(headless_clients.CANARY)
        with patch.object(maintenance, "BASE", root / "app"):
            suite = unittest.TestSuite()
            for name in ("declined", "partial", "full"):
                test = RealGuest(name)
                test.home = root / name
                test.home.mkdir(mode=0o700)
                test.real_call = account.solve
                suite.addTest(test)
            if not unittest.TextTestRunner().run(suite).wasSuccessful():
                raise SystemExit(1)
            print(
                "Passed declined, limited and full CLI exchanges with local fixtures."
            )
