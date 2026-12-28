"""Five constrained local decisions, backed by a shared training-only journal."""

import json
import language_model as lm
from search_checkpoint import compact
from vision import sha

ROLES = {
    "research": (
        "Исследователь",
        "Какую гипотезу изучать чаще в новой серии?",
        {
            "trend": "Продолжение снижения на пяти интервалах",
            "bounce": "Отскок против старшего тренда",
            "basis": "Премия фьючерса и финансирование",
        },
    ),
    "math": (
        "Математик",
        "По какому критерию ранжировать прошедшие фильтр формулы?",
        {
            "stable": "Устойчивость в худшей трети периода",
            "risk": "Стресс-результат минус просадка",
            "cost": "Приоритет доходности после издержек",
        },
    ),
    "critic": (
        "Критик",
        "Насколько увеличить издержки для проверки устойчивости?",
        {
            "double": "Удвоить комиссию и проскальзывание",
            "triple": "Утроить комиссию и проскальзывание",
        },
    ),
    "risk": (
        "Риск-менеджер",
        "Выбери предельную просадку для отбора на обучении.",
        {"strict": "До 5%", "normal": "До 10%", "research": "До 15%"},
    ),
    "manager": (
        "Управляющий",
        "Выбери проверочный портфель из допустимых лидеров обучения. На инструмент не более половины капитала.",
        {
            "cash": "Сохранить USDT",
            "btc": "50% BTC, остаток в USDT",
            "eth": "50% ETH, остаток в USDT",
            "both": "По 50% на BTC и ETH",
        },
    ),
}


class Council:
    def __init__(self, previous, seed, complete, replay=None):
        self.seed = seed
        self.log = []
        self.complete = complete
        self.replay = replay
        self.memory = (
            previous["memory"]
            if previous
            else dict(days=0, trials=0, topics={}, recent=[])
        )
        self.notes = []

    def ask(self, role, fallback, *, context=None, allowed=None):
        title, task, options = ROLES[role]
        menu = options if allowed is None else {k: options[k] for k in allowed}
        if role != list(ROLES)[len(self.log)] or fallback not in menu:
            raise ValueError("TEAM_PHASE")
        state = dict(
            days=self.memory["days"],
            topics=self.memory["topics"],
            last=self.memory["recent"][-2:],
            discussion=self.notes,
            training=context,
        )
        prompt = lm.chat(
            "Ты "
            + title
            + " виртуальной лаборатории. Выбери один разрешённый вариант для исследования.",
            task
            + " Верни только код варианта. "
            + json.dumps([menu, state], ensure_ascii=False, sort_keys=True),
        )
        grammar = "root ::= " + " | ".join(lm.literal(k) for k in menu) + "\n"
        seed = self.seed + len(self.log)
        answer = None
        if self.replay is not None:
            original = self.replay[len(self.log)]
            if original["mode"] == "model":
                answer = original["choice"]
        elif self.complete is not None:
            try:
                answer = self.complete(prompt, grammar, seed)
            except (ValueError, TimeoutError, OSError):
                pass
        valid = isinstance(answer, str) and answer in menu
        chosen = answer if valid else fallback
        decision = dict(
            role=role,
            title=title,
            task=task,
            choice=chosen,
            decision=menu[chosen],
            mode="model" if valid else "fallback",
            options=list(menu),
            promptHash=sha(compact([prompt, grammar, seed])),
        )
        self.log.append(decision)
        self.notes.append([title, menu[chosen]])
        return chosen

    def strategy(self):
        least = min(
            ROLES["research"][2],
            key=lambda k: self.memory["topics"].get(k, {}).get("days", 0),
        )
        topic = self.ask("research", least)
        goal = self.ask("math", "stable")
        stress = 2 if self.ask("critic", "triple") == "double" else 3
        risk = {"strict": 5, "normal": 10, "research": 15}[self.ask("risk", "strict")]
        return dict(theme=topic, objective=goal, stress=stress, risk=risk)

    def manage(self, leaders):
        available = ["cash"]
        summary = {}
        for asset, rows in leaders.items():
            best = next((r for r in rows if r["eligible"]), None)
            if best:
                available.append(asset.lower())
                m = best["train"]
                summary[asset] = dict(
                    leg=best["leg"],
                    trades=m["trades"],
                    netPct=round(m["netPct"], 2),
                    stressPct=round(m["stressPct"], 2),
                    stressDrawdownPct=round(m["stressDrawdownPct"], 2),
                )
            else:
                summary[asset] = "Нет допуска"
        if len(available) == 3:
            available.append("both")
        decision = self.ask("manager", "cash", allowed=available, context=summary)
        return {a: 0.5 for a in leaders if decision in ("both", a.lower())}

    def remember(self, day, config, counts):
        # Only pre-test statistics cross into the prompts of subsequent days.
        trials = sum(c["tested"] for c in counts.values())
        passed = sum(c["passed"] for c in counts.values())
        topics = dict(self.memory["topics"])
        theme = config["theme"]
        old = topics.get(theme, dict(days=0, passed=0, trials=0))
        topics[theme] = dict(
            days=old["days"] + 1,
            passed=old["passed"] + passed,
            trials=old["trials"] + trials,
        )
        note = dict(day=day, **config, passed=passed, trials=trials)
        return dict(
            days=self.memory["days"] + 1,
            trials=self.memory["trials"] + trials,
            topics=topics,
            recent=(self.memory["recent"] + [note])[-30:],
        )
