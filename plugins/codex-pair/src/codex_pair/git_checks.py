"""Owner-only, consent-bound tests of the exact proposed Git merge."""

import secrets
import subprocess

from . import git_data as data, git_merge, git_sandbox, git_tasks as tasks
from .files import check
from .membership import encode

REQUIRED = "Для этой версии нужны успешно пройденные тесты. Повторите git-test"
STALE = "Изменились версия, разрешения или тесты. Проверьте заново"
BIND = ("result", "target", "tree", "diff_sha256", "revision", "epoch")


def approved(task, view):
    """A started run, including an interrupted one, is a gate on every acceptance path."""
    run = task.get("tests")
    check(run == view["checks"].get("tests"), REQUIRED)
    if run:
        check(run["status"] == "passed" and run["result"] == task["result"]
              and all(run[k] == view[k] for k in BIND), REQUIRED)


def prepare(p, key, tests, files):
    tasks.owner(p)
    task = tasks.record(p, key)
    check(not task.get("artifact"), "Запуск тестов доступен для задач с кодом")
    check(not git_merge.applied(p, task), "Завершите запись принятого решения через git-merge")
    tests = data.paths(tests)
    check(all(name.endswith(".py") for name in tests), "Выберите тесты unittest в файлах .py")
    extra = data.paths(files) if files else []
    selected = data.paths(sorted(set(task["files"] + tests + extra)))
    view, updates = git_merge.evaluate(p, task, preview_only=True)
    check(view["clean"], "Сначала разрешите конфликт")
    previous = task.get("tests")
    if previous:
        check(set(previous["suite"]) <= set(tests), "Нельзя исключать уже запрошенные тесты")
    # Read the merge result, never a modified working file or the unmerged topic branch.
    remaining = [name for name in selected if name not in updates]
    original = data.blobs(p.root, view["target"], remaining, p.key) if remaining else {}
    merged = original | {name: value for name, value in updates.items() if value is not None}
    suite = {name: data.file_content(name, raw, p.key, syntax=True) for name, (_, raw) in merged.items()}
    manifest = tasks.fingerprints(merged)
    proof = {k: view[k] for k in BIND}
    proof.update(suite=tests, input_sha256=data.digest(encode(manifest)),
                 engine=git_sandbox.backend(), seconds=git_sandbox.SECONDS)
    plan = {k: view[k] for k in ("project", "profile", "id", "source", "branch", "peer", "diff")}
    plan.update(proof, command="python -IBS -X utf8 · unittest", previous=previous, files=manifest,
                contents={name: raw.decode() for name, raw in suite.items()})
    return plan, proof, suite


def run(p, key, tests, files=None, *, confirmed=None):
    """Compare the exact review twice, persist only receipts, and never hold SQLite during tests."""
    with p.transaction():
        plan, proof, suite = prepare(p, key, tests, files)
        if confirmed is None:
            return plan
        check(plan == confirmed, STALE)
        check(proof["engine"], git_sandbox.UNAVAILABLE)
        running = dict(proof, run=secrets.token_hex(16), status="running")
        tasks.save(p, dict(tasks.record(p, key), tests=running))

    def guard():
        task = tasks.record(p, key)
        check(task["state"] == "review" and task.get("tests") == running, STALE)
        tasks.basis(p, task)

    try:
        outcome = git_sandbox.execute(proof["engine"], suite, proof["suite"], guard)
    except (OSError, subprocess.SubprocessError):
        outcome = {"status": "error"}
    with p.transaction():
        guard()
        task = tasks.record(p, key)
        view, _ = git_merge.evaluate(p, task, preview_only=True)
        check(view["clean"] and all(view[k] == proof[k] for k in BIND), STALE)
        receipt = dict(running, **outcome)
        tasks.save(p, dict(task, tests=receipt))
        return receipt
