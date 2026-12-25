"""Civil-period expectations and lifecycle checks over projected evidence."""

from calendar import monthrange
from dataclasses import dataclass
from datetime import date, timedelta
from enum import StrEnum
from itertools import pairwise
from typing import TYPE_CHECKING

from jbt.checks.results import Check, CheckKind, CheckStatus
from jbt.domain.canonical import json_text
from jbt.domain.ids import SemanticKey

if TYPE_CHECKING:
    from jbt.domain.time import TimeRole

_DAY = timedelta(days=1)


class Cadence(StrEnum):
    """Supported civil schedules, independent of evidence arrival."""

    MONTHLY = "monthly"
    QUARTERLY = "quarterly"
    ANNUAL = "annual"
    IRREGULAR = "irregular"
    MONTHLY_CYCLE = "monthly_cycle"


class CoverageReason(StrEnum):
    """Closed vocabulary of coverage evaluation outcomes."""

    INTERVAL_UNION = "interval_union"
    CYCLE = "cycle"
    CYCLE_COUNT = "cycle_count"
    CYCLE_FRAGMENT = "cycle_fragment"
    CYCLE_OVERLAP = "cycle_overlap"


_MONTHS = {Cadence.MONTHLY: 1, Cadence.QUARTERLY: 3, Cadence.ANNUAL: 12}


@dataclass(frozen=True, slots=True, order=True)
class Period:
    """A nonempty half-open civil interval."""

    start: date
    end: date

    def __post_init__(self) -> None:
        """Reject empty or inverted expectations at the owning boundary."""
        if self.start >= self.end:
            message = "nonempty_coverage_period_required"
            raise ValueError(message)


@dataclass(frozen=True, slots=True)
class ExpectedPeriod:
    """One explicit interval and its earliest publication date."""

    period: Period
    due: date


@dataclass(frozen=True, slots=True)
class Policy:
    """One effective account revision, not the account's holding lifetime."""

    account: SemanticKey
    declaration: SemanticKey
    valid_from: date | None
    valid_to: date | None
    opened: date | None
    closed: date | None
    coverage_start: date | None
    cadence: Cadence | None
    bases: tuple[tuple[SemanticKey, TimeRole], ...]
    lag_days: int
    explicit: tuple[ExpectedPeriod, ...]
    cycle_end_day: int | None
    tolerance_days: int

    def applies(self, when: date) -> bool:
        """Resolve policy without confusing revision validity with lifecycle."""
        return (self.valid_from is None or self.valid_from <= when) and (
            self.valid_to is None or when < self.valid_to
        )


@dataclass(frozen=True, slots=True)
class Claim:
    """A live completeness segment from one statement movement part."""

    statement: SemanticKey
    account: SemanticKey
    basis: SemanticKey
    role: TimeRole
    period: Period


@dataclass(frozen=True, slots=True)
class Movement:
    """A projected position movement, including its resolved civil date."""

    identity: SemanticKey
    account: SemanticKey
    when: date | None


def gaps(period: Period, coverage: tuple[Period, ...]) -> tuple[Period, ...]:
    """Subtract an interval union, preserving exact uncovered boundaries."""
    cursor = period.start
    missing = []
    for candidate in sorted(coverage):
        start, end = max(period.start, candidate.start), min(period.end, candidate.end)
        if end <= cursor or start >= period.end:
            continue
        if start > cursor:
            missing.append(Period(cursor, start))
        cursor = max(cursor, end)
    if cursor < period.end:
        missing.append(Period(cursor, period.end))
    return tuple(missing)


def _month(index: int, day: int) -> date:
    year, month = divmod(index, 12)
    return date(year, month + 1, min(day, monthrange(year, month + 1)[1]))


def _calendar(policy: Policy, horizon: date) -> tuple[ExpectedPeriod, ...]:
    if policy.coverage_start is None or policy.cadence is None:
        return ()
    start = max(policy.coverage_start, policy.valid_from or date.min)
    closed_end = policy.closed + _DAY if policy.closed is not None else date.max
    horizon_end = horizon + _DAY
    stop = min(horizon_end, closed_end, policy.valid_to or date.max)
    if start >= stop:
        return ()
    if policy.cadence == Cadence.IRREGULAR:
        candidates = policy.explicit
    else:
        step = _MONTHS[policy.cadence]
        index = start.year * 12 + start.month - 1
        index -= index % step
        candidates = tuple(
            ExpectedPeriod(
                Period(_month(i, 1), _month(i + step, 1)),
                _month(i + step, 1) - _DAY + timedelta(days=policy.lag_days),
            )
            for i in range(index, stop.year * 12 + stop.month, step)
            if i + step < 10000 * 12
        )
    results = []
    for candidate in candidates:
        end = min(candidate.period.end, closed_end)
        left, right = max(start, candidate.period.start), min(stop, end)
        due = max(
            candidate.due if end == candidate.period.end else end - _DAY,
            end - _DAY + timedelta(days=policy.lag_days),
        )
        if left < right and end <= horizon_end and due <= horizon:
            results.append(ExpectedPeriod(Period(left, right), due))
    return tuple(results)


def _wire(periods: tuple[Period, ...]) -> list[dict[str, str]]:
    return [
        {"start": period.start.isoformat(), "end": period.end.isoformat()}
        for period in periods
    ]


@dataclass(frozen=True, slots=True)
class CoverageOutcome:
    """One evaluated due coverage period."""

    account: SemanticKey
    declaration: SemanticKey
    basis: SemanticKey
    period: Period
    status: CheckStatus
    reason: CoverageReason
    gaps: tuple[Period, ...]
    matching_statements: int | None

    def to_check(self) -> Check:
        """Project this typed outcome into the generic Check wire shape."""
        return Check(
            SemanticKey(
                f"coverage:{self.account.value}:{self.basis.value}:"
                f"{self.period.start}:{self.period.end}:{self.declaration.value}"
            ),
            CheckKind.COVERAGE,
            self.status,
            json_text({"basis": self.basis.value, "period": _wire((self.period,))[0]}),
            json_text(
                {
                    "gaps": _wire(self.gaps),
                    "reason": self.reason.value,
                    "matching_statements": self.matching_statements,
                }
            ),
            None,
            self.account,
            (),
            policies=(self.declaration,),
        )


@dataclass(frozen=True, slots=True)
class _Expectation:
    """One due period of one account basis."""

    policy: Policy
    basis: SemanticKey
    period: Period

    def outcome(
        self,
        missing: tuple[Period, ...],
        reason: CoverageReason,
        matches: int | None = None,
    ) -> CoverageOutcome:
        """Pass only a gap-free period with at most one matching cycle."""
        status = (
            CheckStatus.PASS
            if not missing
            and matches in {None, 1}
            and reason != CoverageReason.CYCLE_OVERLAP
            else CheckStatus.FAIL
        )
        return CoverageOutcome(
            account=self.policy.account,
            declaration=self.policy.declaration,
            basis=self.basis,
            period=self.period,
            status=status,
            reason=reason,
            gaps=missing,
            matching_statements=matches,
        )


def _statement_windows(claims: tuple[Claim, ...]) -> tuple[Period, ...]:
    by_statement: dict[SemanticKey, list[Period]] = {}
    for claim in claims:
        by_statement.setdefault(claim.statement, []).append(claim.period)
    windows = []
    for spans in by_statement.values():
        ordered = sorted(spans)
        window = Period(ordered[0].start, ordered[-1].end)
        if not gaps(window, tuple(ordered)):
            windows.append(window)
    return tuple(windows)


def _cycle_result(
    expectation: _Expectation, chain: Period, claims: tuple[Claim, ...]
) -> CoverageOutcome:
    period = expectation.period
    windows = _statement_windows(claims)
    fragment = period.end < chain.end
    tolerance = timedelta(days=expectation.policy.tolerance_days)
    candidates = tuple(
        window
        for window in windows
        if window.end > period.start and abs(window.end - chain.end) <= tolerance
    )
    latest = candidates[0].end if not fragment and len(candidates) == 1 else period.end
    continuity = gaps(
        Period(chain.start, latest), tuple(claim.period for claim in claims)
    )
    overlapping = sorted(
        window
        for window in windows
        if window.start < latest and window.end > chain.start
    )
    overlaps = any(left.end > right.start for left, right in pairwise(overlapping))
    reason = (
        CoverageReason.CYCLE_OVERLAP
        if overlaps
        else CoverageReason.CYCLE_FRAGMENT
        if fragment
        else CoverageReason.CYCLE
        if len(candidates) == 1
        else CoverageReason.CYCLE_COUNT
    )
    return expectation.outcome(
        continuity,
        reason,
        None if fragment else len(candidates),
    )


def _cycles(
    policy: Policy, basis: SemanticKey, claims: tuple[Claim, ...], horizon: date
) -> tuple[CoverageOutcome, ...]:
    if policy.coverage_start is None or policy.cycle_end_day is None:
        message = "cycle_policy_required"
        raise ValueError(message)
    start = max(policy.coverage_start, policy.valid_from or date.min)
    stop = min(horizon, policy.closed or date.max, policy.valid_to or date.max)
    results = []
    for index in range(
        start.year * 12 + start.month - 1, stop.year * 12 + stop.month + 1
    ):
        nominal = _month(index, policy.cycle_end_day)
        end = min(nominal, policy.closed or date.max)
        left = max(start, _month(index - 1, policy.cycle_end_day) + _DAY)
        right = min(end + _DAY, policy.valid_to or date.max)
        due = end + timedelta(days=policy.tolerance_days + policy.lag_days)
        if left < right and due <= horizon:
            expectation = _Expectation(policy, basis, Period(left, right))
            chain = Period(start, nominal + _DAY)
            results.append(_cycle_result(expectation, chain, claims))
    return tuple(results)


def _vacuous_pass(
    key: str, kind: CheckKind, policies: tuple[Policy, ...]
) -> tuple[Check, ...]:
    return (
        Check(
            SemanticKey(key),
            kind,
            CheckStatus.PASS,
            0,
            0,
            None,
            None,
            (),
            policies=tuple(policy.declaration for policy in policies),
        ),
    )


def evaluate_coverage(
    policies: tuple[Policy, ...], claims: tuple[Claim, ...], *, horizon: date
) -> tuple[CoverageOutcome, ...]:
    """Evaluate each due expectation; missing evidence fails explicitly."""
    results: list[CoverageOutcome] = []
    for policy in policies:
        if policy.cadence is None:
            continue
        for basis, role in policy.bases:
            selected = tuple(
                claim
                for claim in claims
                if (claim.account, claim.basis, claim.role)
                == (policy.account, basis, role)
            )
            if policy.cadence == Cadence.MONTHLY_CYCLE:
                results.extend(_cycles(policy, basis, selected, horizon))
                continue
            covered = tuple(c.period for c in selected)
            results.extend(
                _Expectation(policy, basis, expected.period).outcome(
                    gaps(expected.period, covered), CoverageReason.INTERVAL_UNION
                )
                for expected in _calendar(policy, horizon)
            )
    return tuple(results)


def coverage_checks(
    policies: tuple[Policy, ...], claims: tuple[Claim, ...], *, horizon: date
) -> tuple[Check, ...]:
    """Report each due expectation; missing evidence is an evaluable failure."""
    outcomes = evaluate_coverage(policies, claims, horizon=horizon)
    if not outcomes:
        return _vacuous_pass("coverage:no_due_periods", CheckKind.COVERAGE, policies)
    return tuple(outcome.to_check() for outcome in outcomes)


@dataclass(frozen=True, slots=True)
class LifecycleViolation:
    """One movement falling outside its account's declared open interval."""

    identity: SemanticKey
    account: SemanticKey
    when: date | None
    status: CheckStatus
    policies: tuple[SemanticKey, ...]

    def to_check(self) -> Check:
        """Project this violation into the generic Check wire shape."""
        return Check(
            SemanticKey(f"lifecycle:{self.identity.value}"),
            CheckKind.LIFECYCLE,
            self.status,
            "movement within the applicable account open interval",
            self.when.isoformat() if self.when is not None else "unknown_date",
            None,
            self.account,
            (),
            policies=self.policies,
        )


def evaluate_lifecycle(
    policies: tuple[Policy, ...], movements: tuple[Movement, ...]
) -> tuple[LifecycleViolation, ...]:
    """Never waive missing applicable policy or an out-of-lifetime movement."""
    failures: list[LifecycleViolation] = []
    for movement in movements:
        applicable = tuple(
            policy
            for policy in policies
            if policy.account == movement.account
            and movement.when is not None
            and policy.applies(movement.when)
        )
        if len(applicable) == 1:
            policy = applicable[0]
            if (
                movement.when is not None
                and (policy.opened is None or policy.opened <= movement.when)
                and (policy.closed is None or movement.when <= policy.closed)
            ):
                continue
        failures.append(
            LifecycleViolation(
                identity=movement.identity,
                account=movement.account,
                when=movement.when,
                status=(
                    CheckStatus.FAIL
                    if movement.when is not None
                    else CheckStatus.NOT_EVALUABLE
                ),
                policies=tuple(
                    policy.declaration
                    for policy in policies
                    if policy.account == movement.account
                ),
            )
        )
    return tuple(failures)


def lifecycle_checks(
    policies: tuple[Policy, ...], movements: tuple[Movement, ...]
) -> tuple[Check, ...]:
    """Never waive missing applicable policy or an out-of-lifetime movement."""
    violations = evaluate_lifecycle(policies, movements)
    if not violations:
        return _vacuous_pass("lifecycle", CheckKind.LIFECYCLE, policies)
    return tuple(violation.to_check() for violation in violations)
