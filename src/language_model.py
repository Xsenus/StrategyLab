"""Two independent, offline language passes. No prices, file paths or code in prompts."""

from contextlib import contextmanager
import hashlib
import json
import os
import random
import re
import shutil
import tempfile
import zipfile
from pathlib import Path

from strategy_catalog import FAMILIES, RULES, SINGLE
from vision import SYMBOLS

MODEL = "Qwen2.5-1.5B-Instruct Q4_K_M"
GGUF_SHA = "6a1a2eb6d15622bf3c96857206351ba97e1af16c30d7a74ee38970e434e9407e"
ZIP_SHA = "f634577312f4c58956322892f0deff22b218a9b705df7a2e88757ff7b35e1743"
ENGINE = "llama.cpp b13739"
BUDGET = 3
RISKS = {
    "fees": "Частые сделки могут съесть преимущество. Утроить расходы.",
    "lag": "Движение может закончиться до исполнения. Отложить сделку ещё на два дня.",
    "both": "На резком рынке одновременно растут затраты и задержка. Удвоить оба параметра.",
}
STRESSES = {"fees": (30, 0), "lag": (10, 2), "both": (20, 1)}
MAX_REPLY = 4096


def stage(assets, folder):
    """Extract only the pinned CPU executable and its libraries, never the server."""
    with (assets / "llama.zip").open("rb") as f:
        if hashlib.file_digest(f, "sha256").hexdigest() != ZIP_SHA:
            raise ValueError("RUNTIME_HASH")
        f.seek(0)
        with zipfile.ZipFile(f) as archive:
            for name in archive.namelist():
                if re.fullmatch(
                    r"(ggml(-base|-cpu-[a-z0-9]+)?|libomp|llama(-common|-completion-impl)?|mtmd)\.dll|llama-completion\.exe",
                    name,
                ):
                    archive.extract(name, folder)
    model = folder / "qwen.gguf"
    shutil.copyfile(assets / model.name, model)
    with model.open("rb") as f:
        if hashlib.file_digest(f, "sha256").hexdigest() != GGUF_SHA:
            raise ValueError("MODEL_HASH")


@contextmanager
def workspace(assets):
    if "STRATEGYLAB_MODEL_PIPE" in os.environ:
        from model_windows import _workspace

        with _workspace() as (root, profile):
            if not profile or root.parent != assets.resolve():
                raise ValueError("MODEL_WORKSPACE")
            yield root, profile
    else:
        with tempfile.TemporaryDirectory(dir=assets) as tmp:
            yield Path(tmp), None


@contextmanager
def offline(assets):
    if os.name != "nt":
        raise ValueError("WINDOWS_REQUIRED")
    from model_windows import container, launch

    if shutil.disk_usage(assets).free < 22 * 1024**3:
        raise ValueError("DISK_RESERVE")
    with workspace(assets) as (root, profile):
        folder = root / "inference"
        with container(folder, profile) as sid:
            stage(assets, folder)

            def complete(prompt, grammar, seed):
                (folder / "input.txt").write_bytes(prompt.encode())
                (folder / "rules.gbnf").write_bytes(grammar.encode())
                args = [
                    "--offline",
                    "--no-conversation",
                    "--no-display-prompt",
                    "--no-escape",
                    "--log-disable",
                    "--no-warmup",
                    "-m",
                    "qwen.gguf",
                    "-f",
                    "input.txt",
                    "--grammar-file",
                    "rules.gbnf",
                    "-t",
                    "4",
                    "-c",
                    "3072",
                    "-n",
                    "640",
                    "--temp",
                    "0.65",
                    "--seed",
                    str(seed),
                ]
                output = bytearray()

                def receive(chunk):
                    if len(output) + len(chunk) > MAX_REPLY:
                        raise ValueError("REPLY_SIZE")
                    output.extend(chunk)

                with open(os.devnull, "rb") as source:
                    launch(
                        folder, sid, source, feed=receive, seconds=130, completion=args
                    )
                return (
                    output.decode()
                    .strip()
                    .removeprefix("\x1b[33m\x1b[0m")
                    .removesuffix(" [end of text]")
                    .strip()
                )

            yield complete


def menu(seed, previous):
    """Rotate the choice set before generating any performance numbers."""
    rng = random.Random(seed)
    used = set(previous)
    pool = list(FAMILIES)
    rng.shuffle(pool)
    groups = []
    heads = rng.sample(SINGLE[7:], 2) + [rng.choice(SINGLE[:7])]
    for i, head in enumerate(heads):
        symbol = SYMBOLS[(seed + i) % 2]
        choices = {}
        # Each turn reserves a new mechanism. Other options include single rules.
        for family in sorted(
            pool, key=lambda f: (head not in f.split("-and-"), f != head)
        ):
            periods = [n for n in range(5, 121) if key(symbol, family, n) not in used]
            if not periods:
                continue
            choices[family] = sorted(rng.sample(periods, min(6, len(periods))))
            if len(choices) == 6:
                break
        if len(choices) < 2:
            raise ValueError("POOL_EXHAUSTED")
        # Sample one of the offered pairs and one of its windows for control.
        control = rng.choice(list(choices))
        period = rng.choice(choices[control])
        del choices[control]
        pool = [f for f in pool if f not in choices and f != control]
        groups.append((symbol, choices, (control, period)))
    return groups


def key(symbol, family, n):
    return f"{symbol[:3]}-{family}-{n}"


def chat(role, task):
    return f"<|im_start|>system\n{role}<|im_end|>\n<|im_start|>user\n{task}<|im_end|>\n<|im_start|>assistant\n"


def literal(text):
    return json.dumps(text, ensure_ascii=False)


def grammar(options):
    # Each item is a tuple. Enforce the length and dependencies while decoding;
    # the host checks them again before admitting any candidate.
    rules = [f"r{i} ::= {v}" for i, v in enumerate(options)]
    return 'root ::= "[" r0 "," r1 "," r2 "]"\n' + "\n".join(rules) + "\n"


def questions(groups):
    slots, choices = [], []
    for symbol, menu_items, _ in groups:
        choices.append(symbol + " " + json.dumps(menu_items, separators=(",", ":")))
        slots.append(
            " | ".join(
                f'{literal("[" + literal(f) + ",")} ({" | ".join(literal(str(n)) for n in ns)}) "," reason "]"'
                for f, ns in menu_items.items()
            )
        )
    prompt = chat(
        "Ты исследователь рынка. Составь три разные проверяемые гипотезы на русском языке. Не предсказывай числа.",
        "В каждой строке собери одно правило из названия и одного допустимого периода в днях. "
        "Суффикс -and- требует обоих условий. Последнее поле — короткая гипотеза "
        "о поведении покупателей или продавцов (до 8 слов). Не перечисляй условия и индикаторы. "
        "Пример гипотезы — После резкого падения продавцов станет меньше. "
        "Формат JSON из трёх троек [правило,период,гипотеза].\n"
        + "\n".join(f"{f} {r}" for f, r in RULES.items())
        + "\n"
        + "\n".join(choices),
    )
    return prompt, grammar(
        slots
    ) + 'reason ::= "\\"" [А-ЯЁ] [а-яё]{1,16} (" " [а-яё]{1,17}){3,10} ".\\""\n'


def challenge(ideas):
    prompt = chat(
        "Ты независимый критик. Для каждой стратегии выбери самый опасный сценарий исполнения.",
        "Верни ровно три кода в JSON-массиве в исходном порядке. "
        "fees — дорогие сделки, lag — запоздалая реакция, both — умеренное ухудшение обоих условий.\n"
        + "\n".join(f"{f} {r}" for f, r in RULES.items())
        + "\n"
        + "\n".join(f"{f} {n} дней" for f, n, _ in ideas),
    )
    return prompt, grammar([" | ".join(literal(literal(k)) for k in RISKS)] * BUDGET)


def run_agent(groups, seed, complete):
    prompt, syntax = questions(groups)
    ideas = json.loads(complete(prompt, syntax, seed))
    if type(ideas) is not list or len(ideas) != BUDGET:
        raise ValueError("PROPOSAL_BUDGET")
    for idea, (_, choices, _) in zip(ideas, groups, strict=True):
        if not (
            type(idea) is list
            and len(idea) == 3
            and type(idea[0]) is str
            and idea[0] in choices
            and type(idea[1]) is int
            and idea[1] in choices[idea[0]]
            and type(idea[2]) is str
            and re.fullmatch(r"[А-ЯЁ][а-яё]{1,16}( [а-яё]{1,17}){3,10}\.", idea[2])
        ):
            raise ValueError("INVALID_HYPOTHESIS")
    second, grammar2 = challenge(ideas)
    risks = json.loads(complete(second, grammar2, seed + 1))
    if (
        type(risks) is not list
        or len(risks) != BUDGET
        or not all(type(x) is str and x in RISKS for x in risks)
    ):
        raise ValueError("INVALID_CHALLENGE")
    return ideas, risks
