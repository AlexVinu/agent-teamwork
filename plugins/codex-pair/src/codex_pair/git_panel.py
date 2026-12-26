"""The native panel calls the same owner checks and Git operations as the CLI."""

from . import git_checks, git_exchange, git_hub, git_merge, git_pull, git_renew, git_tasks as tasks
from .files import check

FIELDS = {
    "initialize": set(),
    "start": {"to", "files", "text", "destination", "full_history", "parallel", "delivery"},
    "result": {"id", "stem"},
    "review": {"id", "received"},
    "finish": {"id", "received"},
    "test": {"id", "tests", "files"},
    "merge": {"id"},
    "renew": {"id"},
    "revert": {"id"},
    "cancel": {"id"},
    "pr-publish": {"id"},
    "pr-status": {"id"},
    "pr-inspect": {"id"},
    "pr-accept": {"id"},
    "branch-publish": {"id"},
    "branch-inspect": {"id"},
    "branch-accept": {"id"},
}
INVALID = "Проверьте параметры действия Git"


def merge(p, key, confirmed):
    """Do not record an interrupted merge during preview. Recovery needs its own click."""
    with p.transaction():
        task = tasks.record(p, key)
        check(task["state"] == "review", "Нужна задача на ревью")
        if git_merge.applied(p, task):
            receipt = dict(id=key, project=str(p.root), profile=p.code, branch=task["source"],
                           recovery=True, decision=task["decision"])
            if confirmed is None:
                return receipt
            check(confirmed == receipt, tasks.STALE)
            return git_merge.accept(p, task, task["decision"])
        if confirmed is None:
            return git_merge.evaluate(p, task)[0]
    check(not confirmed.get("recovery"), tasks.STALE)
    return git_merge.merge(p, key, confirmed=confirmed)


def perform(p, action, args, *, confirmed=None):
    """Network actions require a separately confirmed, locally reconstructed plan."""
    tasks.owner(p)
    check(isinstance(action, str) and action in FIELDS and isinstance(args, dict)
          and (args.keys() == FIELDS[action]
               or (action == "start" and args.keys() == FIELDS[action] | {"area"})), INVALID)
    plan = None
    if confirmed is not None:
        check(action != "review" and isinstance(confirmed, dict)
              and confirmed.keys() == {"action", "plan"} and confirmed["action"] == action
              and isinstance(confirmed["plan"], dict) and confirmed["plan"], INVALID)
        plan = confirmed["plan"]
    route = action.split("-")[0]
    if route in ("pr", "branch"):
        check(p.get("git", {}).get("mode") == route, git_hub.STALE)
    if action == "initialize":
        from . import changes

        result = changes.initialize(p, confirmed=plan)
        if plan is not None:
            return result
    elif action in ("pr-publish", "branch-publish"):
        result = git_hub.publication(p, args["id"], confirmed=plan)
        if plan is not None:
            if route == "branch":
                return {"id": args["id"], "compare": result, "commit": plan["commit"], "branch": plan["branch"]}
            return {"id": args["id"], "pull": result, "commit": plan["commit"]}
    elif action in ("pr-status", "pr-inspect", "branch-inspect"):
        result = git_pull.request(p, args["id"], status=action == "pr-status", branch=route == "branch")
        if plan is not None:
            check(plan == result, git_pull.STALE)
            if action == "pr-status":
                return git_pull.status(p, plan)
            view = git_pull.inspect(p, plan)
            return {"id": args["id"], "confirmation": {
                "action": route + "-accept", "plan": {"query": plan, "view": view},
            }}
    elif action in ("pr-accept", "branch-accept"):
        check(plan and plan.keys() == {"query", "view"} and isinstance(plan["view"], dict)
              and plan["query"] == git_pull.request(p, args["id"], branch=route == "branch"), git_pull.STALE)
        result = git_pull.inspect(p, plan["query"], confirmed=plan["view"])
    elif action == "start":
        check(args["destination"] is None or isinstance(args["destination"], str), INVALID)
        result = tasks.start(p, **args, confirmed=plan)
    elif action == "result":
        from . import git_results

        result = git_results.propose(p, args["id"], args["stem"], confirmed=plan)
    elif action in ("finish", "review"):
        key = args["id"]
        check(type(args["received"]) is bool, INVALID)
        patch = git_exchange.received(p, key) if args["received"] else None
        if action == "review":
            reviewed = tasks.review(p, key, patch=patch)
            result = {k: reviewed[k] for k in (
                "project", "id", "agent", "base", "branch", "result", "origin",
                "received_commit", "files", "changes", "diff", "diff_sha256", "patch_sha256",
            ) if k in reviewed}
        else:
            result = tasks.finish(p, key, patch=patch, confirmed=plan)
    elif action == "test":
        check(isinstance(args["files"], list), INVALID)
        result = git_checks.run(p, args["id"], args["tests"], args["files"], confirmed=plan)
    elif action == "merge":
        result = merge(p, args["id"], plan)
    elif action == "renew":
        result = git_renew.renew(p, args["id"], confirmed=plan)
    elif action == "revert":
        result = git_merge.revert(p, args["id"], confirmed=plan)
    else:
        result = tasks.cancel(p, args["id"], confirmed=plan)
    if plan is None:
        return {"action": action, "plan": result}
    if action == "test":
        return {"id": args["id"], **{k: result[k] for k in (
            "status", "total", "failed", "skipped", "errors", "unexpected"
        ) if k in result}}
    compact = {key: result[key] for key in ("id", "state", "branch", "directory", "result", "delivery")
               if result.get(key) is not None}
    if "accepted" in result:
        compact["commit"] = result["accepted"]["commit"]
    return compact
