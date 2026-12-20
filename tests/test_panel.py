import asyncio
import json
import secrets
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from codex_pair import account, dashboard
from codex_pair.store import Project


class PanelTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.panel = dashboard.Panel(self.root / "home")
        for mock in (
            patch.object(account, "identity", AsyncMock(return_value="mock")),
            patch.object(
                dashboard,
                "Project",
                lambda root: Project(root, self.root / (Path(root).name + "-state")),
            ),
        ):
            mock.start()
            self.addCleanup(mock.stop)

    def call(self, op, folder="demo", **kwargs):
        path = self.root / folder
        path.mkdir(exist_ok=True)
        return asyncio.run(self.panel.call(dict(op=op, root=str(path), **kwargs)))

    def test_project_controls(self):
        a = self.call("open", mode="owner", name="alice")
        b = self.call("open", "work", mode="member")
        c = self.call(
            "invite",
            name="bob",
            key=b["public_id"],
            role="worker",
            manager=a["public_id"],
            areas=["api"],
        )
        self.assertNotIn("secret", json.dumps(c))
        joined = self.call(
            "join", "work", invite=json.dumps(c["invite"]), owner=a["public_id"]
        )
        self.assertEqual(len(joined["team"]), 2)
        jobs = [
            {"text": "first", "area": "api"},
            {"text": "second", "to": "bob", "area": "api"},
        ]
        group = self.call("distribute", args={"jobs": jobs})
        batch = group["groups"][0]["batch"]
        self.assertEqual(group["groups"][0]["total"], 2)
        parts = self.call("progress", args={"batch": batch})["result"]
        self.assertEqual([x["to"] for x in parts], ["bob", "bob"])
        self.assertEqual(self.call("collect", batch=batch)["result"]["pending"], 2)
        self.assertEqual(self.call("status", "work")["groups"], [])
        cfg = self.call(
            "policy",
            "work",
            types=["task", "answer"],
            files=[],
            accept=False,
            peers=["alice"],
            auto=["alice"],
        )
        self.assertEqual(cfg["policy"]["auto"], [a["public_id"]])
        self.assertEqual(len(self.call("remove", key=b["public_id"])["team"]), 1)
        self.assertEqual(len(self.call("forget", "work")), 1)

    def test_http(self):
        token = secrets.token_urlsafe(32)
        with dashboard.server(self.panel, token) as srv:
            thread = threading.Thread(target=srv.serve_forever, daemon=True)
            thread.start()
            base = f"http://127.0.0.1:{srv.server_port}"
            try:
                for auth, origin in [("", base), (token, "https://example.invalid")]:
                    with self.assertRaises(HTTPError) as err:
                        urlopen(
                            Request(
                                base + "/api",
                                data=b"{}",
                                headers={
                                    "Authorization": "Bearer " + auth,
                                    "Origin": origin,
                                },
                            ),
                            timeout=3,
                        )
                    with err.exception:
                        self.assertEqual(err.exception.code, 403)
                with urlopen(
                    Request(
                        base + "/api",
                        data=b'{"op":"list"}',
                        headers={"Authorization": "Bearer " + token, "Origin": base},
                    ),
                    timeout=3,
                ) as reply:
                    self.assertEqual(json.load(reply), [])
                with urlopen(base, timeout=3) as page:
                    self.assertNotIn(token.encode(), page.read())
            finally:
                srv.shutdown()
