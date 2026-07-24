"""Deterministic verdict arbitration and reaction selection."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from enum import StrEnum

from agentic_rv.errors import ProtocolError
from agentic_rv.models import (
    CanonicalEvent,
    CommonVerdict,
    Decision,
    FailureMode,
    JSONValue,
    MonitorResponse,
    Reaction,
    ResponseStatus,
)


class PolicyStrategy(StrEnum):
    """Built-in multi-monitor arbitration strategies."""

    DENY_OVERRIDES = "deny_overrides"
    UNANIMOUS = "unanimous"
    PRIORITY = "priority"


ReplacementValidator = Callable[[CanonicalEvent, JSONValue], JSONValue]


@dataclass(frozen=True, slots=True)
class PolicyConfig:
    """Deployment policy independent of any monitor formalism or adapter SDK."""

    strategy: PolicyStrategy = PolicyStrategy.DENY_OVERRIDES
    failure_mode: FailureMode = FailureMode.CLOSED
    reject_reaction: Reaction = Reaction.BLOCK
    optional_reject_reaction: Reaction = Reaction.LOG
    observe_reaction: Reaction = Reaction.LOG
    permit_reaction: Reaction = Reaction.ALLOW
    unsupported_fallback: Reaction = Reaction.ESCALATE
    allow_replacement_proposals: bool = False
    posthoc_reject_reaction: Reaction = Reaction.ESCALATE
    posthoc_error_reaction: Reaction = Reaction.LOG


class DecisionPolicy:
    """Combine normalized monitor responses and select a supported reaction."""

    def __init__(
        self,
        config: PolicyConfig | None = None,
        *,
        replacement_validator: ReplacementValidator | None = None,
    ) -> None:
        self.config = config or PolicyConfig()
        self._replacement_validator = replacement_validator

    def select(
        self,
        event: CanonicalEvent,
        responses: Sequence[MonitorResponse],
        *,
        deadline_exceeded: bool = False,
    ) -> Decision:
        if event.decision is None:
            raise ProtocolError("decision policy received an observation event")
        self._validate_responses(event, responses)
        supported = event.decision.supported_reactions
        ordered = tuple(
            sorted(responses, key=lambda item: (-int(item.mandatory), -item.priority, item.monitor_id))
        )
        mandatory = tuple(item for item in ordered if item.mandatory)

        candidate: Reaction
        decisive: tuple[MonitorResponse, ...]
        reason: str
        replacement: JSONValue = None

        if deadline_exceeded:
            candidate = self._failure_reaction()
            decisive = mandatory or ordered
            reason = f"overall decision deadline expired under fail-{self.config.failure_mode.value} policy"
        elif not ordered:
            candidate, decisive, reason = self.config.permit_reaction, (), "no synchronous monitor applies"
        elif self.config.strategy is PolicyStrategy.PRIORITY:
            top = ordered[0]
            candidate, reason = self._reaction_for(top)
            decisive = (top,)
        else:
            rejects = tuple(item for item in mandatory if item.verdict is CommonVerdict.REJECT)
            failures = tuple(item for item in mandatory if self._is_failure(item))
            if rejects:
                candidate, decisive = self.config.reject_reaction, rejects
                reason = "at least one mandatory monitor rejected the operation"
            elif failures:
                candidate, decisive = self._failure_reaction(), failures
                reason = f"mandatory monitor failure under fail-{self.config.failure_mode.value} policy"
            elif (
                self.config.strategy is PolicyStrategy.UNANIMOUS
                and mandatory
                and any(item.verdict is not CommonVerdict.PERMIT for item in mandatory)
            ):
                non_permits = tuple(item for item in mandatory if item.verdict is not CommonVerdict.PERMIT)
                candidate, decisive = self._failure_reaction(), non_permits
                reason = "not every mandatory monitor returned permit"
            else:
                optional_rejects = tuple(
                    item for item in ordered if not item.mandatory and item.verdict is CommonVerdict.REJECT
                )
                if optional_rejects:
                    candidate, decisive = self.config.optional_reject_reaction, optional_rejects
                    reason = "an optional monitor rejected the operation"
                else:
                    candidate, decisive = self.config.permit_reaction, mandatory
                    reason = "all applicable mandatory monitors permit the operation"

        if candidate is Reaction.REPLACE:
            try:
                replacement = self._select_replacement(event, decisive)
            except Exception as exc:
                replacement = None
                reason += f"; replacement validation failed ({type(exc).__name__}: {exc})"
            if replacement is None:
                candidate = self._replacement_fallback()
                reason += "; no valid replacement was available"

        candidate = self._authorize(candidate, decisive)
        selected = self._supported(candidate, supported)
        if selected is not candidate:
            reason += f"; {candidate.value} unsupported, selected {selected.value}"

        return Decision(
            event_id=event.event_id,
            reaction=selected,
            responses=ordered,
            reason=reason,
            replacement=replacement if selected is Reaction.REPLACE else None,
            deadline_exceeded=deadline_exceeded,
        )

    def select_advisory(
        self,
        event: CanonicalEvent,
        response: MonitorResponse,
    ) -> Decision | None:
        """Map a post-hoc/late response to a non-retroactive reaction.

        Permit responses require no action. Reject/error contributions are still
        passed through monitor authorization and the adapter's post-hoc capability
        set. They can never retroactively block or replace the completed operation.
        """

        self._validate_responses(event, (response,))
        if response.status is ResponseStatus.RETURNED and response.verdict is CommonVerdict.PERMIT:
            return None
        if response.status is ResponseStatus.RETURNED and response.verdict is CommonVerdict.REJECT:
            candidate = self.config.posthoc_reject_reaction
            reason = f"post-hoc monitor {response.monitor_id} rejected the observed prefix"
        else:
            candidate = self.config.posthoc_error_reaction
            reason = (
                f"post-hoc monitor {response.monitor_id} produced "
                f"{response.status.value}/{response.verdict.value}"
            )
        candidate = self._authorize(candidate, (response,))
        selected = self._supported(candidate, event.posthoc_reactions)
        if selected is not candidate:
            reason += f"; {candidate.value} unsupported, selected {selected.value}"
        return Decision(
            event_id=event.event_id,
            reaction=selected,
            responses=(response,),
            reason=reason,
        )

    def _reaction_for(self, response: MonitorResponse) -> tuple[Reaction, str]:
        if self._is_failure(response):
            return self._failure_reaction(), (
                f"highest-priority monitor {response.monitor_id} failed under "
                f"fail-{self.config.failure_mode.value} policy"
            )
        if response.verdict is CommonVerdict.REJECT:
            return (
                self.config.reject_reaction if response.mandatory else self.config.optional_reject_reaction,
                f"highest-priority monitor {response.monitor_id} rejected the operation",
            )
        if response.verdict is CommonVerdict.PERMIT:
            return self.config.permit_reaction, f"highest-priority monitor {response.monitor_id} permits"
        return self._failure_reaction(), f"highest-priority monitor {response.monitor_id} is inconclusive"

    @staticmethod
    def _is_failure(response: MonitorResponse) -> bool:
        return response.status in {
            ResponseStatus.ERROR,
            ResponseStatus.TIMEOUT,
            ResponseStatus.NO_VERDICT,
        } or response.verdict in {CommonVerdict.ERROR, CommonVerdict.INCONCLUSIVE}

    def _failure_reaction(self) -> Reaction:
        if self.config.failure_mode is FailureMode.OPEN:
            return self.config.permit_reaction
        if self.config.failure_mode is FailureMode.OBSERVE_ONLY:
            return self.config.observe_reaction
        return self.config.reject_reaction

    def _replacement_fallback(self) -> Reaction:
        """Return a concrete reaction when replacement cannot be performed.

        ``reject_reaction`` commonly selects ``replace``. Reusing that value
        after proposal validation fails would create an internally inconsistent
        decision: ``reaction=replace`` with no replacement payload. Prefer the
        preventive built-in fallback in that one case; monitor authorization
        and adapter capability negotiation still apply below.
        """

        if self.config.reject_reaction is Reaction.REPLACE:
            return Reaction.BLOCK
        return self.config.reject_reaction

    def _authorize(
        self,
        candidate: Reaction,
        decisive: Sequence[MonitorResponse],
    ) -> Reaction:
        if candidate in {Reaction.ALLOW, Reaction.LOG} or not decisive:
            return candidate
        if all(candidate in item.allowed_reactions for item in decisive):
            return candidate
        return self.config.observe_reaction

    def _supported(self, candidate: Reaction, supported: frozenset[Reaction]) -> Reaction:
        if candidate in supported:
            return candidate
        order = (
            self.config.unsupported_fallback,
            Reaction.ABORT,
            Reaction.PAUSE,
            Reaction.REQUEST_APPROVAL,
            Reaction.ESCALATE,
            Reaction.LOG,
            Reaction.ALLOW,
            Reaction.BLOCK,
            Reaction.COMPENSATE,
            Reaction.REPLACE,
        )
        for fallback in order:
            if fallback in supported:
                return fallback
        raise ProtocolError("adapter advertised no usable reaction")

    @staticmethod
    def _validate_responses(
        event: CanonicalEvent,
        responses: Sequence[MonitorResponse],
    ) -> None:
        identifiers: set[str] = set()
        for response in responses:
            if response.event_id != event.event_id:
                raise ProtocolError(
                    f"monitor {response.monitor_id!r} responded for event "
                    f"{response.event_id!r}, expected {event.event_id!r}"
                )
            if response.monitor_id in identifiers:
                raise ProtocolError(f"duplicate response from monitor {response.monitor_id!r}")
            identifiers.add(response.monitor_id)

    def _select_replacement(
        self,
        event: CanonicalEvent,
        responses: Sequence[MonitorResponse],
    ) -> JSONValue:
        if not self.config.allow_replacement_proposals or self._replacement_validator is None:
            return None
        for response in responses:
            if response.replacement is not None and Reaction.REPLACE in response.allowed_reactions:
                return self._replacement_validator(event, response.replacement)
        return None
