from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Literal

type Action = Literal["now", "digest", "drop"]


@dataclass(frozen=True)
class Candidate:
    id: str
    item: str | None
    title: str
    summary: str
    urgency: str
    source: str
    # Why the owner already asked for exactly this notice. Non-empty sends it
    # now unless the owner's own limits (quiet hours, the daily cap) say wait.
    requested: str = ""
    # The last moment at which hearing it still lets the owner act, if there is one.
    act_by: float | None = None


@dataclass(frozen=True)
class Rules:
    """What the owner allows. Quiet hours may cross midnight; equal ends mean none."""

    quiet_start: int = 23
    quiet_end: int = 8
    limit: int = 5
    # Minutes the owner needs between hearing something and its act_by.
    lead: int = 60

    def quiet(self, hour: int) -> bool:
        if self.quiet_start <= self.quiet_end:
            return self.quiet_start <= hour < self.quiet_end
        return hour >= self.quiet_start or hour < self.quiet_end


@dataclass(frozen=True)
class NotifyContext:
    hour: int
    recent: int
    feedback: tuple[str, ...] = ()
    quiet_start: int = Rules.quiet_start
    quiet_end: int = Rules.quiet_end
    limit: int = Rules.limit
    lead: int = Rules.lead
    # The current time and the next morning digest. Both 0 in a bare context,
    # which then judges no deadline.
    now: float = 0
    digest: float = 0

    @property
    def rules(self) -> Rules:
        return Rules(self.quiet_start, self.quiet_end, self.limit, self.lead)


# Reactions a source needs before they count, and how far they must lean.
_ENOUGH = 3
_LEAN = 2
_WEIGHT = {"useful": 1, "not_useful": -1}


def leaning(feedback: Sequence[str]) -> Action | None:
    """Where the owner's last ten answers about a source point, if they agree.

    Silence is not an answer: many useful notices never get a reaction.
    """
    said = [_WEIGHT[r] for r in feedback if r in _WEIGHT][-10:]
    if len(said) < _ENOUGH:
        return None
    return "digest" if sum(said) <= -_LEAN else "now" if sum(said) >= _LEAN else None


def decide(candidate: Candidate, context: NotifyContext) -> tuple[Action, str] | None:
    if "never" in context.feedback:
        return "drop", "主人要求不再推送"
    if candidate.urgency == "urgent":
        return "now", "需尽快处理"
    # Kept for the morning, it would arrive too late to use. That matters more
    # than the hour, the cap or how earlier notices were received.
    if (
        context.digest
        and candidate.act_by is not None
        and context.now < candidate.act_by <= context.digest + context.lead * 60
    ):
        return "now", "等到早报就来不及了"
    if context.rules.quiet(context.hour):
        return "digest", "免打扰时段"
    if context.recent >= context.limit:
        return "digest", "达到每日上限"
    match leaning(context.feedback):
        case "digest":
            return "digest", "你最近几次都说这类提醒没用，先放进早报"
        case "now" if not candidate.requested:
            return "now", "你最近几次都说这类提醒有用"
    return None


def when(candidate: Candidate, context: NotifyContext) -> float:
    """When to send a notice that goes now: at night, as late as it still helps."""
    if (
        candidate.urgency == "urgent"
        or candidate.act_by is None
        or not context.rules.quiet(context.hour)
    ):
        return context.now
    return max(context.now, candidate.act_by - context.lead * 60)


def morning(now: datetime, hour: int) -> float:
    at = now.replace(hour=hour, minute=0, second=0, microsecond=0)
    return (at if at > now else at + timedelta(days=1)).timestamp()
