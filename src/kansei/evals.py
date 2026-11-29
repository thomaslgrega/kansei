import asyncio
import hashlib
import random
import re
import sys
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal, NamedTuple, get_args

import httpx
from openai import AsyncOpenAI
from pydantic import BaseModel
from sqlalchemy.orm import Session

from kansei import (
    JobPosting,
    boards_to_fetch,
    fetch_all,
    is_candidate,
    model_input,
    validate,
)
from kansei.config import settings
from kansei.db import engine
from kansei.llm import (
    SPECIALTIES,
    JapaneseLevel,
    JapaneseRequired,
    Jlpt,
    RemotePolicy,
    Seniority,
    Specialties,
    Specialty,
    cost_usd,
    extract,
    normalize_specialties,
    openai_client,
    prompt_snapshot,
)
from kansei.sources import fetch_url

EVALS = Path(__file__).resolve().parents[2] / "evals"
POSTINGS = EVALS / "postings.jsonl"
MANIFEST = EVALS / "manifest.jsonl"
LABELS = EVALS / "labels.jsonl"
RUNS = EVALS / "runs"
TEST_RUNS = RUNS / "test"
PROMPTS = EVALS / "prompts"

MARK = re.compile(
    r"japanese|日本語|jlpt|remote|hybrid|on-?site|office|リモート|在宅|出社|ハイブリッド|オフィス|勤務"
    r"|senior|junior|staff|principal|シニア|ジュニア"
    r"|qualifications|nice to have|what you.ll need|必須条件|歓迎条件",
    re.IGNORECASE,
)
# Whole heading lines only: 業務 also appears inside requirement sentences.
DUTIES = re.compile(
    r"^\W*([^。、\s]{0,20}業務内容|業務について|仕事内容|職務内容|職種概要"
    r"|(key |primary )?responsibilities|what you.ll do|what you will do|the impact you will have"
    r"|about the role|job description)\W*$",
    re.IGNORECASE,
)
TEST_BOARDS = ["lever:mujininc", "greenhouse:databricks", "greenhouse:datadog", "greenhouse:paypaycard"]

Split = Literal["dev", "test"]


class FrozenPosting(BaseModel):
    url: str
    title: str
    text: str
    frozen_at: datetime
    split: Split = "dev"


class ManifestEntry(BaseModel):
    url: str
    title: str
    chars: int
    sha256: str
    frozen_at: datetime
    split: Split = "dev"


class Label(BaseModel):
    url: str
    seniority: Seniority
    japanese_required: JapaneseRequired
    japanese_level: JapaneseLevel
    jlpt: Jlpt
    remote_policy: RemotePolicy
    must_have_skills: list[str] | None = None
    specialties: Specialties | None = None

FIELDS = [name for name in Label.model_fields if name not in {"url", "must_have_skills", "specialties"}]


class SkillDiff(NamedTuple):
    found: set[str]
    extra: set[str]
    missed: set[str]


def score(labels: list[Label], predictions: list[Label]) -> dict[str, list[str]]:
    predicted = {p.url: p for p in predictions}
    missing = [label.url for label in labels if label.url not in predicted]
    if missing:
        raise ValueError(f"no prediction for {', '.join(missing)}")
    return {
        field: [
            label.url for label in labels
            if getattr(label, field) != getattr(predicted[label.url], field)
        ]
        for field in FIELDS
    }


def compare_skills(labels: list[Label], predictions: list[Label]) -> dict[str, SkillDiff]:
    predicted = {p.url: p.must_have_skills for p in predictions}
    diffs = {}
    for label in labels:
        want, got = label.must_have_skills, predicted[label.url]
        if want is None or got is None:
            continue
        want, got = set(want), set(got)
        diffs[label.url] = SkillDiff(found=want & got, extra=got - want, missed=want - got)
    return diffs


def precision_recall_f1(diffs: list[SkillDiff]) -> tuple[float, float, float]:
    found = sum(len(d.found) for d in diffs)
    extra = sum(len(d.extra) for d in diffs)
    missed = sum(len(d.missed) for d in diffs)
    precision = found / (found + extra) if found + extra else 0.0
    recall = found / (found + missed) if found + missed else 0.0
    f1 = 2 * precision * recall / (precision + recall) if precision + recall else 0.0
    return precision, recall, f1


def skill_misses(labels: list[Label], runs: list[list[Label]]) -> Counter[str]:
    misses = Counter()
    for predictions in runs:
        for url, diff in compare_skills(labels, predictions).items():
            if diff.extra or diff.missed:
                misses[url] += 1
    return misses


def specialty_pairs(labels: list[Label], predictions: list[Label]) -> list[tuple[str, set[str], set[str]]]:
    predicted = {p.url: p.specialties for p in predictions}
    return [
        (label.url, set(label.specialties), set(predicted[label.url]))
        for label in labels
        if label.specialties is not None and predicted[label.url] is not None
    ]


def specialty_misses(labels: list[Label], predictions: list[Label]) -> list[str]:
    return [url for url, want, got in specialty_pairs(labels, predictions) if want != got]


def per_specialty(labels: list[Label], predictions: list[Label]) -> dict[Specialty, SkillDiff]:
    """Per specialty, the postings it was rightly given, wrongly given, and missed on."""
    pairs = specialty_pairs(labels, predictions)
    diffs = {}
    for specialty in SPECIALTIES:
        diff = SkillDiff(
            found={url for url, want, got in pairs if specialty in want and specialty in got},
            extra={url for url, want, got in pairs if specialty not in want and specialty in got},
            missed={url for url, want, got in pairs if specialty in want and specialty not in got},
        )
        if any(diff):
            diffs[specialty] = diff
    return diffs


def per_board(jobs: list[JobPosting], k: int) -> list[JobPosting]:
    taken = Counter()
    picked = []
    for job in jobs:
        if taken[job.token] < k:
            taken[job.token] += 1
            picked.append(job)
    return picked


def add_new(frozen: list[FrozenPosting], fetched: list[FrozenPosting]) -> list[FrozenPosting]:
    seen = {posting.url for posting in frozen}
    new = {posting.url: posting for posting in fetched if posting.url not in seen}
    return frozen + list(new.values())


def manifest_entry(posting: FrozenPosting) -> ManifestEntry:
    return ManifestEntry(
        url=posting.url,
        title=posting.title,
        chars=len(posting.text),
        sha256=hashlib.sha256(posting.text.encode("utf-8")).hexdigest(),
        frozen_at=posting.frozen_at,
        split=posting.split,
    )


def write_manifest() -> None:
    postings = load(POSTINGS, FrozenPosting)
    save(MANIFEST, [manifest_entry(posting) for posting in postings])
    print(f"{len(postings)} postings in {MANIFEST.name}")


def load[T: BaseModel](path: Path, model: type[T]) -> list[T]:
    if not path.exists():
        return []
    lines = path.read_text(encoding="utf-8").splitlines()
    return [model.model_validate_json(line) for line in lines if line.strip()]


def save(path: Path, records: list[BaseModel]) -> None:
    path.parent.mkdir(exist_ok=True)
    path.write_text("".join(r.model_dump_json() + "\n" for r in records), encoding="utf-8")


async def freeze(boards: list[str], urls: list[str], split: Split = "dev", k: int | None = None) -> None:
    results = await fetch_all(boards)
    for board, result in results.items():
        if isinstance(result, Exception):
            print(f"skipped {board}: {result}")
    jobs = [job for r in results.values() if not isinstance(r, Exception) for job in validate(r)[0]]
    in_japan = [job for job in jobs if is_candidate(job)]
    random.Random(17).shuffle(in_japan)
    if k is not None:
        in_japan = per_board(in_japan, k)

    async with httpx.AsyncClient(timeout=settings.request_timeout) as http:
        pasted = [JobPosting.model_validate(await fetch_url(http, url)) for url in urls]
        selected = in_japan + pasted
        texts = await asyncio.gather(*(model_input(http, job) for job in selected))

    now = datetime.now(UTC)
    fetched = [
        FrozenPosting(url=str(job.url), title=job.title, text=text, frozen_at=now, split=split)
        for job, text in zip(selected, texts)
    ]
    frozen = load(POSTINGS, FrozenPosting)
    merged = add_new(frozen, fetched)
    save(POSTINGS, merged)
    print(f"{len(merged) - len(frozen)} new, {len(frozen)} already frozen, {len(merged)} in {POSTINGS.name}")
    write_manifest()


def ask(field: str, values: tuple[str, ...]) -> str:
    options = "  ".join(f"{i}={value}" for i, value in enumerate(values, 1))
    while True:
        answer = input(f"{field}   {options}\n> ").strip()
        if answer.isdigit() and 1 <= int(answer) <= len(values):
            return values[int(answer) - 1]


def ask_skills(text: str) -> list[str]:
    while True:
        answer = input("must_have_skills    comma-separated, exactly as written, empty for none\n ")
        skills = [skill.strip() for skill in re.split(r"[,、，]", answer) if skill.strip()]
        missing = [skill for skill in skills if skill not in text]
        if not missing:
            return skills
        print(f"not in the posting as written: {', '.join(missing)}")


def ask_specialties() -> list[Specialty]:
    options = "  ".join(f"{i}={value}" for i, value in enumerate(SPECIALTIES, 1))
    while True:
        answer = input(f"specialties    space-separated, empty for other   {options}\n> ")
        numbers = answer.replace(",", " ").split()
        if all(n.isdigit() and 1 <= int(n) <= len(SPECIALTIES) for n in numbers):
            return normalize_specialties([SPECIALTIES[int(n) - 1] for n in numbers])


async def predict(llm: AsyncOpenAI, limit: asyncio.Semaphore, posting: FrozenPosting) -> tuple[Label, float]:
    async with limit:
        response = await extract(llm, posting.text)
        facts = response.output_parsed.model_dump(include=set(Label.model_fields))
        return Label(url=posting.url, **facts), cost_usd(response.usage, response.model)


async def run(split: Split) -> None:
    labeled = {label.url for label in load(LABELS, Label)}
    postings = [p for p in load(POSTINGS, FrozenPosting) if p.url in labeled and p.split == split]
    llm = openai_client()
    limit = asyncio.Semaphore(settings.llm_concurrency)
    results = await asyncio.gather(*(predict(llm, limit, p) for p in postings))

    sha, prompt = prompt_snapshot()
    PROMPTS.mkdir(parents=True, exist_ok=True)
    (PROMPTS / f"{sha}.json").write_text(prompt + "\n", encoding="utf-8")
    runs = TEST_RUNS if split == "test" else RUNS
    path = runs / f"{datetime.now(UTC):%Y-%m-%dT%H%M%S}-{settings.openai_model}-{sha}.jsonl"
    save(path, [prediction for prediction, _ in results])
    print(f"{len(results)} postings, ${sum(cost for _, cost in results):.4f}, saved {path.name}")


def print_posting(posting: FrozenPosting, mark: re.Pattern[str] = MARK) -> None:
    print("\n" + "=" * 72)
    for line in posting.text.splitlines():
        print(("» " if mark.search(line) else "  ") + line)
    print(f"\n{posting.url}")


def show(urls: list[str]) -> None:
    for posting in load(POSTINGS, FrozenPosting):
        if posting.url in urls:
            print_posting(posting)


def report(run: Path) -> None:
    predicted = {p.url: p for p in load(run, Label)}
    everything = load(LABELS, Label)
    labels = [label for label in everything if label.url in predicted]
    wrong = score(labels, list(predicted.values()))
    titles = {entry.url: entry.title for entry in load(MANIFEST, ManifestEntry)}
    n = len(labels)

    print(f"{run.name} against {n} of {len(everything)} labels\n")
    for field, urls in wrong.items():
        value, count = Counter(getattr(label, field) for label in labels).most_common(1)[0]
        right = n - len(urls)
        print(f"{field:18} {right:2}/{n}    {right / n:4.0%}    always {value}: {count / n:4.0%}")

    by_url = {label.url: label for label in labels}
    for field, urls in wrong.items():
        for url in urls:
            print(f"\n{field}: you {getattr(by_url[url], field)}, model {getattr(predicted[url], field)}")
            print(f"  {titles[url]}\n  {url}")
    diffs = compare_skills(labels, list(predicted.values()))
    if diffs:
        precision, recall, f1 = precision_recall_f1(list(diffs.values()))
        print(f"{'must_have_skills':18} P {precision:4.0%}  R {recall:4.0%}  F1 {f1:4.0%}    {len(diffs)} postings")
        found, extra, missed = (sum(len(d[i]) for d in diffs.values()) for i in range(3))
        print(f"{'':18} {found} found, {extra} extra, {missed} missed")
    else:
        print(f"{'must_have_skills':18} not in this run")
    for url, diff in diffs.items():
        if diff.extra or diff.missed:
            extra = ", ".join(sorted(diff.extra)) or "-"
            missed = ", ".join(sorted(diff.missed)) or "-"
            print(f"\nmust_have_skills: model extra {extra} | missed {missed}")
            print(f"  {titles[url]}\n  {url}")

    print_specialties(labels, list(predicted.values()), titles)


def print_specialties(labels: list[Label], predictions: list[Label], titles: dict[str, str]) -> None:
    n = len(specialty_pairs(labels, predictions))
    if not n:
        print(f"\n{'specialties':18} not in this run")
        return
    misses = specialty_misses(labels, predictions)
    print(f"\n{'specialties':18} {n - len(misses):2}/{n}    {(n - len(misses)) / n:4.0%}    exact set")
    for specialty, diff in per_specialty(labels, predictions).items():
        precision, recall, _ = precision_recall_f1([diff])
        print(
            f"  {specialty:16} P {precision:4.0%}  R {recall:4.0%}    "
            f"{len(diff.found)} found, {len(diff.extra)} extra, {len(diff.missed)} missed"
        )
    by_url = {label.url: label for label in labels}
    predicted = {p.url: p for p in predictions}
    for url in misses:
        you = ", ".join(by_url[url].specialties) or "other"
        model = ", ".join(predicted[url].specialties) or "other"
        print(f"\nspecialties:\n  you:   {you}\n  model: {model}")
        print(f"  {titles[url]}\n  {url}")


def compare(old: str, new: str) -> None:
    runs = {sha: [load(path, Label) for path in sorted(RUNS.glob(f"*-{settings.openai_model}-{sha}.jsonl"))] for sha in (old, new)}
    if missing := [sha for sha, found in runs.items() if not found]:
        sys.exit(f"no runs for prompt {', '.join(missing)}")
    covered = set.intersection(*({p.url for p in run} for found in runs.values() for run in found))
    labels = [label for label in load(LABELS, Label) if label.url in covered]
    titles = {entry.url: entry.title for entry in load(MANIFEST, ManifestEntry)}

    for sha, found in runs.items():
        f1s = [precision_recall_f1(list(compare_skills(labels, run).values()))[2] for run in found]
        print(f"{sha}  F1 " + " ".join(f"{f1:.1%}" for f1 in f1s) + f"  on {len(labels)} postings")

    misses = {sha: skill_misses(labels, found) for sha, found in runs.items()}
    print(f"\n{old}    {new}    runs that got the skills wrong, {len(labels)} postings")
    for url in sorted(misses[old] | misses[new], key=titles.get):
        print(f"{misses[old][url]:>6}/{len(runs[old])}    {misses[new][url]:>6}/{len(runs[new])}    {titles[url]}")


def label(urls: list[str], split: Split = "dev") -> None:
    fields = {name: get_args(Label.model_fields[name].annotation) for name in FIELDS}
    done = {label.url for label in load(LABELS, Label)}
    todo = [p for p in load(POSTINGS, FrozenPosting) if p.url not in done and p.split == split and (not urls or p.url in urls)]
    if not todo:
        print(f"nothing to label in {split}")

    for posting in todo:
        print_posting(posting)
        answers = {name: ask(name, values) for name, values in fields.items()}
        answers["must_have_skills"] = ask_skills(posting.text)
        answers["specialties"] = ask_specialties()
        with LABELS.open("a", encoding="utf-8") as f:
            f.write(Label(url=posting.url, **answers).model_dump_json() + "\n")
        done.add(posting.url)
        print(f"saved: {len(done)} labeled")


def label_skills(urls: list[str]) -> None:
    labels = {label.url: label for label in load(LABELS, Label)}
    todo = [
        p for p in load(POSTINGS, FrozenPosting)
        if p.url in labels and labels[p.url].must_have_skills is None and (not urls or p.url in urls)
    ]

    for posting in todo:
        print_posting(posting)
        labels[posting.url].must_have_skills = ask_skills(posting.text)
        save(LABELS, list(labels.values()))
        done = sum(label.must_have_skills is not None for label in labels.values())
        print(f"saved: {done} of {len(labels)} have skills")


def label_specialties(urls: list[str]) -> None:
    labels = {label.url: label for label in load(LABELS, Label)}
    todo = [
        p for p in load(POSTINGS, FrozenPosting)
        if p.url in labels and labels[p.url].specialties is None and (not urls or p.url in urls)
    ]

    for posting in todo:
        print_posting(posting, DUTIES)
        labels[posting.url].specialties = ask_specialties()
        save(LABELS, list(labels.values()))
        done = sum(label.specialties is not None for label in labels.values())
        print(f"saved: {done} of {len(labels)} have specialties")


def main() -> None:
    match sys.argv[1:]:
        case ["freeze", *urls]:
            with Session(engine) as session:
                boards = boards_to_fetch(session, datetime.now(UTC))
            asyncio.run(freeze(boards, urls))
        case ["freeze-test"]:
            asyncio.run(freeze(TEST_BOARDS, [], "test", k=3))
        case ["manifest"]:
            write_manifest()
        case ["run"]:
            asyncio.run(run("dev"))
        case ["run", "test"]:
            asyncio.run(run("test"))
        case ["score"]:
            report(max(RUNS.glob("*.jsonl")))
        case ["score", path]:
            report(Path(path))
        case ["compare", old, new]:
            compare(old, new)
        case ["show", *urls]:
            show(urls)
        case ["label", "test"]:
            try:
                label([], "test")
            except (KeyboardInterrupt, EOFError):
                print("\nstopped. Every label you finished is saved.")
        case ["label", *urls]:
            try:
                label(urls)
            except (KeyboardInterrupt, EOFError):
                print("\nstopped. Every label you finished is saved.")
        case ["skills", *urls]:
            try:
                label_skills(urls)
            except (KeyboardInterrupt, EOFError):
                print("\nstopped. Every posting you finished is saved.")
        case ["specialties", *urls]:
            try:
                label_specialties(urls)
            except (KeyboardInterrupt, EOFError):
                print("\nstopped. Every posting you finished is saved.")
        case _:
            sys.exit("usage: kansei-eval freeze [URL ...] | freeze-test | label [test | URL ...] | skills [URL ...] | specialties [URL ...] | manifest | run [test] | score [RUN] | compare OLD NEW | show URL ...")
