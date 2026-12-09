"""The day's energy and macro targets of Enduo, set as the daily goal in Fitatu (TARGETS=on).

Fitatu keeps its goals per day, but a change applies from today on: there is no way to set the goal of a coming day.
So every pass sets today's goal when Enduo's target of today differs from what this agent set last; the days that
pass keep the goal they had, and the history in Fitatu ends up with the target of each day.

What this agent set last is not what Fitatu shows: Fitatu's apps send the whole of the goal back when anything of the
settings changes, from the copy they hold, and a goal changed by hand stays too. So every pass also reads the goal of
today from Fitatu and sets Enduo's again when they differ (``shown``); a goal that Fitatu does not show after it was
set is sent again at most once an hour (``RETRY_SECONDS``).

Fitatu's "today" is the day in UTC, not in the account's time zone (checked live 2026-12-02: a change sent at 00:03 in
Warsaw, 23:03 UTC, replaced the goal of the day before and showed from the day after). So a goal is sent only while
the day is the same in UTC and in the athlete's time zone (``same_day``); in Warsaw, from 01:00 (02:00 in summer).

Before the first change the goal of the account is kept (fitatu-api's ``previous``). It is put back when Enduo has no
target for the day any more (the calorie window ended) and by ``enduo-fitatu targets --restore``.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol

from .mapping import num, today
from .store import Store, TargetsState
from .sync import ToolCaller

#: kcal per gram of protein, fat and carbohydrate, as Fitatu counts them.
KCAL_PER_G = {"protein": 4, "fat": 9, "carbohydrate": 4}
#: The macros of Fitatu and the target of each in Enduo's nutrition_targets_get.
MACROS = {"protein": "protein_g_target", "fat": "fat_g_target", "carbohydrate": "carbs_g_target"}
#: How long a goal that Fitatu does not show right after it was set waits before it is sent again.
RETRY_SECONDS = 3600


class GoalSetter(Protocol):
    def account(self) -> str:
        """The Fitatu account of the session: the goal on the volume is used only for the account it was set in."""
        ...

    def targets(self, day: str) -> dict[str, Any]:
        """The goal in effect on a day, as fitatu-api's get_targets gives it."""
        ...

    def set_targets(self, arguments: dict[str, Any]) -> dict[str, Any]: ...


def split(kcal: float, grams: dict[str, float]) -> dict[str, int]:
    """Whole percent of the energy for each macro, summing to 100: Fitatu takes no fractions.

    Protein and fat keep their grams as closely as whole percent of ``kcal`` allow and carbohydrate takes the rest, so
    when Enduo's macros do not add up to its energy target, the difference lands on the carbohydrate. When protein and
    fat alone are more than the energy, the three share it in proportion to their energy.
    """
    pct = {macro: round(grams[macro] * KCAL_PER_G[macro] * 100 / kcal) for macro in ("protein", "fat")}
    if sum(pct.values()) <= 100:
        return {"protein": pct["protein"], "fat": pct["fat"], "carbohydrate": 100 - sum(pct.values())}
    energy = {macro: grams[macro] * KCAL_PER_G[macro] for macro in KCAL_PER_G}
    exact = {macro: energy[macro] * 100 / sum(energy.values()) for macro in energy}
    shares = {macro: int(value) for macro, value in exact.items()}
    for macro in sorted(exact, key=lambda m: (shares[m] - exact[m], m))[: 100 - sum(shares.values())]:
        shares[macro] += 1
    return shares


def to_goal(target: dict[str, Any] | None) -> dict[str, Any] | None:
    """The arguments of fitatu-api's set_targets for a day of nutrition_targets_get; None without an energy target.

    Fitatu works the grams out of the energy and whole percent (``split``), so protein and fat may differ from Enduo's
    by up to half a percent of the energy (3 g of protein at 2400 kcal). Without all three macro targets only the energy
    is set and Fitatu keeps its split. Without an energy target it is the energy of the three macros.
    """
    if not target:
        return None
    grams = {macro: num(target.get(field)) for macro, field in MACROS.items()}
    complete = {macro: value for macro, value in grams.items() if value is not None}
    kcal = num(target.get("kcal_target"))
    if kcal is None and len(complete) == len(MACROS):
        kcal = sum(complete[macro] * KCAL_PER_G[macro] for macro in complete)
    if kcal is None or kcal < 1:
        return None
    goal: dict[str, Any] = {"energy_kcal": round(kcal)}
    if len(complete) == len(MACROS) and sum(complete.values()) > 0:
        goal |= {f"{macro}_pct": pct for macro, pct in split(goal["energy_kcal"], complete).items()}
    return goal


def describe(goal: dict[str, Any], result: dict[str, Any] | None = None) -> str:
    """'2400 kcal, protein 28% (168 g), fat 25% (67 g), carbohydrate 47% (282 g)'; the grams as Fitatu answered them."""
    parts = [f"{goal['energy_kcal']} kcal"]
    for macro in KCAL_PER_G:
        pct = goal.get(f"{macro}_pct")
        if pct is None:
            continue
        grams = ((result or {}).get(macro) or {}).get("grams")
        parts.append(f"{macro} {pct}%" + (f" ({grams:g} g)" if isinstance(grams, int | float) else ""))
    return ", ".join(parts)


def shown(goal: dict[str, Any], current: dict[str, Any]) -> bool:
    """Whether the goal Fitatu has (get_targets, or set_targets' answer) is ``goal``: its energy and, when the goal sets
    them, the percent of each macro. Fitatu keeps whole kcal and whole percent; a value it does not give differs."""
    energy = num(current.get("energy"))
    if energy is None or round(energy) != goal["energy_kcal"]:
        return False
    for macro in KCAL_PER_G:
        pct = goal.get(f"{macro}_pct")
        if pct is None:
            continue
        macro_goal = current.get(macro)
        value = num(macro_goal.get("percent")) if isinstance(macro_goal, dict) else None
        if value is None or round(value) != pct:
            return False
    return True


def _energy(current: dict[str, Any]) -> str:
    energy = num(current.get("energy"))
    return "no energy goal" if energy is None else f"{round(energy)} kcal"


def same_day(timezone: str, now: datetime | None = None) -> bool:
    """Whether today in ``timezone`` is today for Fitatu too, which counts the days in UTC: only then a change lands
    on the athlete's today, and not on the day before or after."""
    return today(timezone, now) == today("UTC", now)


def _waiting(day: str, log: Callable[[str], None] | None) -> str:
    if log is not None:
        log(f"Fitatu counts the days in UTC, where it is not {day} yet (or any more): the goal waits until it is.")
    return "waiting"


@dataclass
class TargetOptions:
    timezone: str
    log: Callable[[str], None]
    dry_run: bool = False
    now: datetime | None = None
    #: Where to say that the goal waits for the day in UTC (the command); the service says nothing.
    say_waiting: Callable[[str], None] | None = None


def _previous(result: dict[str, Any]) -> dict[str, Any]:
    """The goal the account had, as set_targets' arguments; the glass size is never changed, so it is left out."""
    previous = {key: value for key, value in (result.get("previous") or {}).items() if key != "water_glass_ml"}
    return previous or {"automatic": True}


def sync_targets(store: Store, fitatu: GoalSetter, enduo: ToolCaller, options: TargetOptions) -> str:
    """Sets today's goal in Fitatu from Enduo when it changed, or when Fitatu no longer shows it. Returns what happened:
    set, unchanged, restored, none, or waiting (the day in UTC is another: the change would land on the wrong day,
    ``same_day``). The service waits without a word; the command and a dry run say why."""
    day = today(options.timezone, options.now)
    answer = enduo.call_tool("nutrition_targets_get", {"date_from": day, "date_to": day})
    days = answer.get("days") if isinstance(answer, dict) else None
    target = next((row for row in days or [] if isinstance(row, dict) and row.get("day") == day), None)
    goal = to_goal(target)
    account = fitatu.account()
    state = store.targets_for(account, options.log, dry_run=options.dry_run)

    if goal is None:
        if state.applied is None:
            return "none"
        original = state.original or {"automatic": True}
        if not same_day(options.timezone, options.now):
            return _waiting(day, options.say_waiting)
        if options.dry_run:
            options.log(f"Would put Fitatu's own goal back ({json.dumps(original)}): Enduo has no target for {day}.")
            return "restored"
        fitatu.set_targets(original)
        store.save_targets(TargetsState(fitatu_account=account))
        options.log(f"No target in Enduo for {day}: Fitatu's own goal is back.")
        return "restored"

    if not same_day(options.timezone, options.now):
        return "unchanged" if goal == state.applied else _waiting(day, options.say_waiting)
    again = ""
    if goal == state.applied:
        current = fitatu.targets(day)
        if shown(goal, current):
            return "unchanged"
        if _set_recently(state, options.now):
            return "unchanged"
        again = f"Fitatu shows {_energy(current)} for {day}, not the goal this agent set: setting it again. "
    source = f" ({target.get('day_type')}, {target.get('target_source')})" if target and target.get("day_type") else ""
    if options.dry_run:
        options.log(f"{again}Would set the goal in Fitatu from {day} on{source}: {describe(goal)}.")
        return "set"

    result = fitatu.set_targets(goal)
    store.save_targets(
        TargetsState(
            fitatu_account=account,
            original=state.original if state.original is not None else _previous(result),
            applied=goal,
            day=day,
            applied_at=(options.now or datetime.now(UTC)).astimezone(UTC).isoformat(timespec="seconds"),
        )
    )
    options.log(
        f"{again}Set the goal in Fitatu from {day} on{source}: {describe(goal, result)}."
        + ("" if result.get("ok", True) else " Fitatu's answer does not show it; check the goal in the app.")
    )
    return "set"


def _set_recently(state: TargetsState, now: datetime | None) -> bool:
    """Whether the goal was set less than RETRY_SECONDS ago: one that Fitatu does not show then is not sent every pass."""
    try:
        applied_at = datetime.fromisoformat(state.applied_at or "")
    except ValueError:
        return False
    if applied_at.tzinfo is None:
        applied_at = applied_at.replace(tzinfo=UTC)
    return (now or datetime.now(UTC)) - applied_at < timedelta(seconds=RETRY_SECONDS)


def restore(
    store: Store,
    fitatu: GoalSetter,
    log: Callable[[str], None],
    dry_run: bool = False,
    timezone: str = "UTC",
    now: datetime | None = None,
) -> bool:
    """Puts back the goal the account had before this agent first set one (`enduo-fitatu targets --restore`)."""
    account = fitatu.account()
    state = store.targets_for(account, log, dry_run=dry_run)
    if state.applied is None and state.original is None:
        log("Nothing to put back: this agent has not set a goal in Fitatu.")
        return False
    original = state.original or {"automatic": True}
    if not same_day(timezone, now):
        _waiting(today(timezone, now), log)
        log("Run `enduo-fitatu targets --restore` again then.")
        return False
    if dry_run:
        log(f"Would put Fitatu's own goal back: {json.dumps(original)}.")
        return True
    fitatu.set_targets(original)
    store.save_targets(TargetsState(fitatu_account=account))
    log(f"Fitatu's own goal is back from today on: {json.dumps(original)}.")
    return True
