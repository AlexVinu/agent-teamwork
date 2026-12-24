"""Validate local drafts before routing. Received packets keep their own wire format."""

import json
from graphlib import CycleError, TopologicalSorter
from typing import Annotated, Required

from pydantic import AfterValidator, Field, TypeAdapter, ValidationError, with_config
from typing_extensions import TypedDict

from .files import MSG_ID, check, safe_name
from .membership import LABEL


def nonblank(text):
    check(text.strip(), "Введите непустой текст задания")
    return text


Text = Annotated[str, Field(strict=True, min_length=1, max_length=16000, pattern=r"\S"), AfterValidator(nonblank)]
Name = Annotated[str, Field(strict=True, pattern=f"^{LABEL.pattern}$")]
Index = Annotated[int, Field(strict=True, ge=1, le=49)]
Source = Annotated[str, Field(strict=True, pattern=f"^{MSG_ID.pattern}$")]
File = Annotated[str, Field(strict=True, min_length=1, max_length=240), AfterValidator(safe_name)]


@with_config(extra="forbid", strict=True, hide_input_in_errors=True)
class Assignment(TypedDict, total=False):
    text: Required[Text]
    to: Name
    area: Name
    file: File
    source: Source


class Job(Assignment, total=False):
    review_of: Index
    after: Annotated[
        list[Index], Field(strict=True, max_length=49, json_schema_extra={"uniqueItems": True})
    ]


class Draft(Assignment, total=False):
    id: Required[Name]
    after: Annotated[list[Name], Field(max_length=49)]
    review_of: Name
    criteria: Text


Jobs = Annotated[list[Job], Field(strict=True, min_length=1, max_length=50)]
_JOB = TypeAdapter(Job)
_GROUP = TypeAdapter(Jobs)
_DRAFT = TypeAdapter(Annotated[list[Draft], Field(strict=True, min_length=1, max_length=50)])


def parse(adapter, value):
    try:
        return adapter.validate_python(value, strict=True)
    except ValidationError:
        # Even the location of an extra field is controlled by the caller.
        raise ValueError("Проверьте поля и типы данных задания") from None


def references(job, index):
    after = job.get("after", [])
    check(len(set(after)) == len(after) and all(n < index for n in after),
          "Зависимости должны ссылаться на разные предыдущие части")
    check(job.get("review_of", 0) < index, "Проверять можно только предыдущую часть")
    check("file" not in job or "source" not in job, "Повторное делегирование только текстом")
    return job


def part(job, index):
    check(type(index) is int and 1 <= index <= 50, "Нужно от 1 до 50 частей")
    return references(parse(_JOB, job), index)


def validate(jobs):
    """Return fresh dictionaries, without normalizing any approved text or paths."""
    group = parse(_GROUP, jobs)
    for index, job in enumerate(group, 1):
        references(job, index)
    return group


def ordered(draft):
    """Compile named local tasks to the existing one-based group protocol."""
    parts = parse(_DRAFT, draft)
    table = {part["id"]: part for part in parts}
    check(len(table) == len(parts), "Номера или имена частей повторяются")
    sorter = TopologicalSorter()
    # Declare all nodes first so an independent ready set respects input order.
    for key in table:
        sorter.add(key)
    for key, part in table.items():
        parents = part.get("after", [])
        check(len(set(parents)) == len(parents), "Зависимости повторяются")
        if "review_of" in part and part["review_of"] not in parents:
            parents = [*parents, part["review_of"]]
        check(all(ref in table for ref in parents), "Неизвестная часть плана")
        sorter.add(key, *parents)
    try:
        names = tuple(sorter.static_order())
    except CycleError:
        raise ValueError("В плане есть цикл зависимостей") from None

    positions = {name: n for n, name in enumerate(names, 1)}
    group = []
    for name in names:
        job = table[name].copy()
        del job["id"]
        if "criteria" in job:
            job["text"] += "\n\nКритерии готовности\n" + job.pop("criteria")
        if "after" in job:
            job["after"] = [positions[ref] for ref in job["after"]]
        if "review_of" in job:
            job["review_of"] = positions[job["review_of"]]
        group.append(job)
    return names, validate(group)


def loads(raw):
    def unique(pairs):
        data = dict(pairs)
        check(len(data) == len(pairs), "Повтор поля в JSON")
        return data

    try:
        check(isinstance(raw, str) and len(raw) <= 1024 * 1024, "Размер плана")
        return json.loads(raw, object_pairs_hook=unique)
    except (ValueError, RecursionError):
        raise ValueError("Проверьте JSON плана и отсутствие повторных полей") from None
