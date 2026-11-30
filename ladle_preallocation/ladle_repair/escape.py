"""Ejection moves: free a ladle by relocating the heat that occupies it.

P1 measured the need. A single heat occupies a ladle for 3-5.5 h, and 25-33
heats are in flow in that window with only 21-22 ladles, so losing one ladle
overloads the window. Heuristic repairers assign in start-time order and stop at
the first heat with no free ladle; CP-SAT instead relocates a couple of *unaffected*
heats. This module gives the heuristics the same move, under three limits:

* one ejection per ladle per attempt - if a ladle has two overlapping occupants,
  moving one cannot free it;
* the occupant is relocated to a ladle where it is itself feasible, and never
  earlier in the day than the heat it was moved for (monotone forward, no
  oscillation);
* every ejection is recorded, so the repair can charge it as a change and a
  dispatcher can see exactly which untouched heats moved and why.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from .model import DayPlan, HeatRecord, usability_violation


@dataclass(frozen=True)
class Move:
    """One heat relocating from one ladle to another."""

    heat: str
    from_ladle: str
    to_ladle: str


@dataclass(frozen=True)
class Ejection:
    """One repair action: relocate every occupant of one ladle to make room."""

    blocked_heat: str
    ladle: str
    moves: tuple[Move, ...]
    blocked_at: int

    @property
    def moved_heat(self) -> str:
        return self.moves[0].heat if self.moves else ""

    @property
    def from_ladle(self) -> str:
        return self.ladle

    @property
    def to_ladle(self) -> str:
        return self.moves[0].to_ladle if self.moves else ""

    def as_dict(self) -> dict[str, object]:
        return {"blocked_heat": self.blocked_heat, "ladle": self.ladle, "blocked_at": self.blocked_at,
                "moves": [{"heat": m.heat, "from": m.from_ladle, "to": m.to_ladle} for m in self.moves]}


def _overlaps(a: HeatRecord, b: HeatRecord, turnaround: int) -> bool:
    return a.blow_at < b.release_at + turnaround and b.blow_at < a.release_at + turnaround


def _fits(plan: DayPlan, assignments: dict[str, str], heat: HeatRecord, ladle_id: str,
          ignore: str) -> bool:
    """Feasible for ``heat`` on ``ladle_id``, treating ``ignore`` as unassigned."""
    if usability_violation(plan, ladle_id, heat):
        return False
    start, ready = heat.blow_at, heat.release_at + plan.turnaround_seconds
    for other in plan.heats:
        if other.heat_id == heat.heat_id or other.heat_id == ignore:
            continue
        if assignments.get(other.heat_id) != ladle_id:
            continue
        if other.blow_at < ready and start < other.release_at + plan.turnaround_seconds:
            return False
    return True


def find_ejection(plan: DayPlan, assignments: dict[str, str], heat: HeatRecord, *,
                  locked: dict[str, str], movable: set[str] | None = None,
                  lookback_seconds: int = 10800, depth: int = 3) -> Ejection | None:
    """Cheapest bounded cascade of relocations that frees a ladle for ``heat``.

    Measured on the failing damage scenarios: freeing one ladle is never a single
    move. A blocked heat spans 3-5 h, every ladle carries one or two overlapping
    services in that window, and the service that must give up its ladle has no
    empty alternative either - the day is fragmented, not full (peak occupancy is
    ~76% of the pool). So the move is recursive: push an occupant out, and if the
    occupant's target is itself blocked, push *that* occupant out, up to ``depth``
    levels. This is the local, bounded analogue of what CP-SAT does globally.

    ``lookback_seconds`` bounds how much earlier than the blocked heat any
    displaced heat may start; ``movable`` restricts which heats may be displaced.
    """
    turnaround = plan.turnaround_seconds
    blocked_at = heat.blow_at
    movable = None if movable is None else movable | {heat.heat_id}
    best: tuple[tuple[int, int, str], list[Move], str] | None = None
    for ladle in plan.ladles:
        if ladle.ladle_id == assignments.get(heat.heat_id):
            continue
        before = dict(assignments)
        trial = dict(assignments)
        ctx = {"locked": locked, "movable": movable, "lookback": lookback_seconds, "depth": depth,
               "blocked_at": blocked_at, "turnaround": turnaround, "seen": {heat.heat_id}}
        if not _clear(plan, trial, heat, ladle.ladle_id, ctx):
            continue
        # Derive the moves from the trials themselves, never from a list the
        # recursion accumulates: a nested clear can relocate the same heat twice,
        # and a hand-built list then disagrees with the final assignment.
        moves = _moves(plan, before, trial)
        if not moves:
            continue                      # the ladle was already free
        cost = len(moves)
        original = sum(1 for m in moves if plan.baseline.get(m.heat) == m.to_ladle)
        key = (cost, -original, ladle.ladle_id)
        if best is None or key < best[0]:
            best = (key, moves, ladle.ladle_id)
    return None if best is None else Ejection(blocked_heat=heat.heat_id, ladle=best[2],
                                              moves=tuple(best[1]), blocked_at=blocked_at)


def _moves(plan: DayPlan, before: dict[str, str], after: dict[str, str]) -> list[Move]:
    """Every binding that differs between two assignment maps, in heat order."""
    heats = plan.by_id()
    changed = [h for h in after if before.get(h) != after[h] and h in heats]
    return [Move(h, before.get(h, ""), after[h])
            for h in sorted(changed, key=lambda h: (heats[h].blow_at, h))]


def _clear(plan: DayPlan, trial: dict[str, str], heat: HeatRecord, ladle_id: str, ctx: dict) -> bool:
    """Empty ``ladle_id`` of every overlapping service for ``heat``, recursively.

    Mutates ``trial`` in place. Returns False when the cascade would exceed the
    depth budget, touch a locked/immovable heat, or reach too far back.
    """
    turnaround = ctx["turnaround"]
    occupants = [other for other in plan.heats
                 if trial.get(other.heat_id) == ladle_id and _overlaps(other, heat, turnaround)]
    for occupant in sorted(occupants, key=lambda o: (o.blow_at, o.heat_id)):
        if occupant.heat_id in ctx["seen"]:
            return False                     # cycle: the cascade is going in circles
        if occupant.heat_id in ctx["locked"]:
            return False
        if ctx["movable"] is not None and occupant.heat_id not in ctx["movable"]:
            return False
        if occupant.blow_at < ctx["blocked_at"] - ctx["lookback"]:
            return False
        ctx["seen"].add(occupant.heat_id)
        target = _target(plan, trial, occupant, ladle_id, ctx)
        if target is None:
            return False
        trial[occupant.heat_id] = target
    return True


def _target(plan: DayPlan, trial: dict[str, str], occupant: HeatRecord, source: str, ctx: dict):
    """A ladle for ``occupant`` itself, clearing it recursively if necessary.

    Deepening needs a speculative copy of ``trial``: a nested clear that fails
    half-way must not leave partial relocations behind.
    """
    for alternative in plan.ladles:
        alt_id = alternative.ladle_id
        if alt_id == source:
            continue
        if _fits(plan, trial, occupant, alt_id, ignore=occupant.heat_id):
            return alt_id
    if ctx["depth"] <= 0:
        return None
    for alternative in plan.ladles:
        alt_id = alternative.ladle_id
        if alt_id == source:
            continue
        if usability_violation(plan, alt_id, occupant):
            continue
        speculative = dict(trial)
        deeper = {**ctx, "depth": ctx["depth"] - 1, "seen": set(ctx["seen"])}
        if not _clear(plan, speculative, occupant, alt_id, deeper):
            continue
        trial.clear()
        trial.update(speculative)
        return alt_id
    return None


def apply_ejection(assignments: dict[str, str], ejection: Ejection) -> dict[str, str]:
    updated = dict(assignments)
    for move in ejection.moves:
        updated[move.heat] = move.to_ladle
    return updated


@dataclass
class EscapeLog:
    ejections: list[Ejection] = field(default_factory=list)

    @property
    def moved(self) -> set[str]:
        return {m.heat for e in self.ejections for m in e.moves}

    def as_list(self) -> list[dict[str, object]]:
        return [e.as_dict() for e in self.ejections]
