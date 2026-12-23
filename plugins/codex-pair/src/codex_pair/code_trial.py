"""Tiny code review exercise. Only finite expressions and small test cases cross the link."""

import bisect
import itertools
import json
import operator
import re

from .files import check

OFFER = "offer-code-review-v1"
DECLINE = "code-declined"
ACCEPT = {n: f"code-accepted-{n}" for n in range(1, 4)}
BROKEN = """def covered(spans, limit):
    total = right = 0
    for start, end in spans:
        stop = max(end, limit)
        left = min(start, right)
        if stop > left:
            total += stop - left
            right = min(right, stop)
    return total
"""
SEARCH = """def lower_bound(xs, x):
    lo, hi = 0, len(xs)
    while lo < hi:
        mid = (lo + hi) // 2
        if xs[mid] < x:
            lo = mid + 1
        else:
            hi = mid
    return lo
"""
EXPRESSIONS = {
    "order": ("spans", "sorted(spans)", "reversed(sorted(spans))"),
    "stop": ("min(end, limit)", "max(end, limit)", "end"),
    "left": ("min(start, right)", "max(start, right)", "start", "max(0, start, right)"),
    "right": ("min(right, stop)", "max(right, stop)", "stop", "right"),
}
FAULTS = ("xs[mid] <= x", "xs[mid] > x", "xs[mid] == x")
BAD = "Неизвестный ответ на задачу с кодом"
INVALID = "invalid-format"
FORMAT = (
    " Return just one JSON object. No Markdown, tools, explanations, or extra fields."
)
FIX = (
    "Repair covered in this synthetic example. Compute length of the union of "
    "unsorted integer half-open intervals clipped to [0,limit). Ignore empty or reversed spans. "
    "Nested, repeated, negative and touching spans are possible. Do not mutate the input. "
    "Return four replacement Python expressions. Use keys order (the iterable), stop, left and right "
    "(right is the assignment inside the if). Choose one expression per key from "
    + json.dumps(EXPRESSIONS)
    + "."
    + FORMAT
    + "\n"
    + BROKEN
)
WITNESS = (
    ' Return keys "condition", "xs", "x", "expected". xs must be a sorted JSON array '
    "of 1 to 6 integers. All elements and x are integers between -3 and 3. "
    "expected must be the correct lower bound, even if the mutant returns a different index."
)
MUTATE = (
    "Write a deliberate bug for my peer to repair in this Python lower_bound, "
    "which must return the first index with value >= x or len(xs) if none. "
    "Supply the replacement condition and a counterexample that actually fails. "
    "Choose condition from "
    + json.dumps(FAULTS)
    + "."
    + WITNESS
    + FORMAT
    + "\n"
    + SEARCH
)


def review(fault):
    check(fault in FAULTS, BAD)
    return (
        "Review my repaired Python lower_bound below. The failing condition was "
        + json.dumps(fault)
        + ". The intended result is the first index with value >= x, or len(xs). "
        "Identify the condition in the corrected code. Design a regression case with duplicate values "
        "that proves the fix by giving different answers for the old and new code."
        + WITNESS
        + FORMAT
        + "\n"
        + SEARCH
    )


def index(prompt):
    if prompt == FIX:
        return 0
    if prompt == MUTATE:
        return 1
    check(prompt in [review(f) for f in FAULTS], BAD)
    return 2


def pairs(items):
    result = dict(items)
    check(len(items) == len(result), BAD)
    return result


def expression(raw, choices):
    check(type(raw) is str and raw.isascii() and raw.isprintable(), BAD)
    # Whitespace may separate tokens, but must never repair a broken name
    # or comparison. No expression supplied by the peer is ever evaluated.
    tokens = re.compile(r"[a-zA-Z0-9_]+|<=|==|[^ ]").findall
    key = tokens(raw)
    for value in choices:
        if tokens(value) == key:
            return value
    raise ValueError(BAD)


def parse(stage, text):
    check(type(text) is str and 0 < len(text) <= 768 and type(stage) is int, BAD)
    data = json.loads(text, object_pairs_hook=pairs)
    check(type(data) is dict, BAD)
    if stage == 0:
        check(data.keys() == EXPRESSIONS.keys(), BAD)
        return {
            key: expression(data[key], choices) for key, choices in EXPRESSIONS.items()
        }
    check(stage in (1, 2) and set(data) == {"condition", "xs", "x", "expected"}, BAD)
    op = expression(
        data["condition"], FAULTS if stage == 1 else (*FAULTS, "xs[mid] < x")
    )
    xs, x, expected = data["xs"], data["x"], data["expected"]
    check(isinstance(xs, list) and 1 <= len(xs) <= 6, BAD)
    check(
        all(type(n) is int and -3 <= n <= 3 for n in [x, *xs]) and xs == sorted(xs), BAD
    )
    check(type(expected) is int and 0 <= expected <= len(xs), BAD)
    return {"condition": op, "xs": xs, "x": x, "expected": expected}


def sanitize(stage, text):
    """Transmit only re-serialized allowed values. Never include a raw response or error."""
    try:
        return json.dumps(parse(stage, text), separators=(",", ":"))
    except (ValueError, TypeError, RecursionError):
        return INVALID


def validate(stage, text):
    return text == INVALID or (isinstance(text, str) and text == sanitize(stage, text))


def fixed_source(fix):
    return (
        BROKEN.replace(" in spans:", " in " + fix["order"] + ":")
        .replace("stop = max(end, limit)", "stop = " + fix["stop"])
        .replace("left = min(start, right)", "left = " + fix["left"])
        .replace("right = min(right, stop)", "right = " + fix["right"])
    )


def covered(spans, limit, fix):
    # Local implementations of the exact permitted expressions. No eval or exec.
    order = EXPRESSIONS["order"].index(fix["order"])
    sequence = spans if order == 0 else sorted(spans, reverse=order == 2)
    total = right = 0
    for start, end in sequence:
        stop = (min(end, limit), max(end, limit), end)[
            EXPRESSIONS["stop"].index(fix["stop"])
        ]
        left = (min(start, right), max(start, right), start, max(0, start, right))[
            EXPRESSIONS["left"].index(fix["left"])
        ]
        if stop > left:
            total += stop - left
            right = (min(right, stop), max(right, stop), stop, right)[
                EXPRESSIONS["right"].index(fix["right"])
            ]
    return total


def interval_score(fix):
    passed = runs = 0
    pairs = tuple(itertools.product(range(-1, 4), repeat=2))
    for n in range(3):
        for spans in itertools.product(pairs, repeat=n):
            for limit in range(5):
                expected = sum(any(a <= i < b for a, b in spans) for i in range(limit))
                runs += 1
                passed += int(covered(spans, limit, fix) == expected)
    return passed, runs


def search(xs, x, condition):
    cmp = dict(
        zip(
            (*FAULTS, "xs[mid] < x"),
            (operator.le, operator.gt, operator.eq, operator.lt),
            strict=True,
        )
    )[condition]
    lo, hi = 0, len(xs)
    while lo < hi:
        mid = (lo + hi) // 2
        if cmp(xs[mid], x):
            lo = mid + 1
        else:
            hi = mid
    return lo


def search_score():
    runs = passed = 0
    for n in range(7):
        for xs in itertools.combinations_with_replacement(range(-3, 4), n):
            for x in range(-4, 5):
                runs += 1
                passed += int(search(xs, x, "xs[mid] < x") == bisect.bisect_left(xs, x))
    return passed, runs


def report(prompt, text):
    stage = index(prompt)
    if text == INVALID:
        return "invalid-format"
    data = parse(stage, text)
    if stage == 0:
        passed, runs = interval_score(data)
        return f"Интервалы · {passed}/{runs}\n" + fixed_source(data)
    condition = data["condition"]
    if stage == 1:
        fault = condition
    else:
        fault = next(option for option in FAULTS if prompt == review(option))
    xs, x = data["xs"], data["x"]
    expected = bisect.bisect_left(xs, x)
    wrong = search(xs, x, fault)
    good = data["expected"] == expected and wrong != expected
    if stage == 2:
        good = good and len(xs) > len(set(xs)) and condition == "xs[mid] < x"
    result = "correct" if good else "incorrect"
    details = f"{result} · {fault} · xs={xs}, x={x}, ответ гостя {data['expected']}, с ошибкой {wrong}, исправлено {expected}"
    if stage == 1:
        passed, runs = search_score()
        return details + f"\nДвоичный поиск · {passed}/{runs}\n" + SEARCH
    return details


def notice():
    return "\n".join(  # noqa: FLY002 - keep each consent detail legible
        (
            "По P2P поступило предложение проверить код Python на этом же соединении.",
            "Дополнительные задания уйдут в OpenAI через ваш Codex и могут расходовать лимит.",
            "Хост получит только выбранные выражения и короткие тестовые примеры.",
            "Текст ответов не исполняется. Личные файлы и команды не нужны.",
            "1. Исправить четыре выражения в функции длины объединения интервалов.",
            BROKEN,
            "2. Подготовить ошибку двоичного поиска и пример, на котором она проявляется.",
            "3. Проверить исправление и подобрать пример с повторяющимися значениями.",
            SEARCH,
            "Для согласия введите yes 1, yes 2 или yes 3. Будут разрешены только первые N заданий.",
            "Отказ · no или 3 минуты без ответа. Остановка теста · Ctrl+C.",
        )
    )
