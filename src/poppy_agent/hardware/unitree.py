"""Unitree-specific command mapping contracts with an inert fake client.

This module deliberately contains no Unitree SDK import.  A future client may
adapt an official SDK object behind :class:`UnitreeCommandClient`, but this
phase only provides the dependency-injected fake implementation.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING, Protocol

from poppy_agent.command import (
    CommandType,
    Posture,
    PostureParameters,
    PresetParameters,
    WaitParameters,
)
from poppy_agent.execution.cancellation import (
    ExecutionCancellationToken,
    ExecutionCancelledError,
)
from poppy_agent.execution.failure import CodedError, FailureCode
from poppy_agent.execution.motion import MotionExecutionStrategy, MotionPlan, MotionSleeper
from poppy_agent.hardware.boundary import HardwareCommandIntent, HardwareCommandPort
from poppy_agent.observability import (
    EXECUTION_PHYSICAL_ACTION_FINISHED,
    EXECUTION_PHYSICAL_ACTION_STARTED,
    EXECUTION_PHYSICAL_SETTLE,
    EXECUTION_PHYSICAL_TRIAL_LOCKED,
    EXECUTION_PHYSICAL_TURN_FINISHED,
    EXECUTION_PHYSICAL_TURN_STARTED,
    log_event,
    safe_exception_type,
)

if TYPE_CHECKING:
    from poppy_agent.execution.open_motion import OpenMotionGuard
    from poppy_agent.execution.trial import TrialGuard

# Interruptible wait used for WAIT, posture settle and preset settle.
ActionWaiter = Callable[[float, "ExecutionCancellationToken | None"], None]

logger = logging.getLogger(__name__)

# Speed-probe settle (used only when a read-only speed source is wired): wait until the
# robot is slower than the threshold, never less than the minimum, never more than the maximum.
SETTLE_MIN_SECONDS = 0.3
SETTLE_MAX_SECONDS = 3.0
SETTLE_POLL_SECONDS = 0.1
SETTLE_SPEED_THRESHOLD_METERS_PER_SECOND = 0.05
_SETTLE_CLOCK_TOLERANCE_SECONDS = 1e-6


class UnitreeCommandOperation(StrEnum):
    """Official high-level operation names represented by the client contract."""

    SIT = "Sit"
    STAND_UP = "StandUp"
    MOVE = "Move"


class UnitreeCommandClient(Protocol):
    """Small dependency-injection boundary for a future official SDK client."""

    def initialize(self) -> None:
        """Prepare the client without specifying a transport here."""

    def sit(self) -> bool:
        """Represent the official Go2 high-level Sit operation."""

    def stand_up(self) -> bool:
        """Represent the official Go2 high-level StandUp operation."""

    def execute_motion(self, plan: MotionPlan) -> bool:
        """Represent a future SDK Move call after strategy planning."""

    def shutdown(self) -> None:
        """Release client resources."""


class StreamingMotion(Protocol):
    """Client method that streams a planned motion and owns its duration."""

    def __call__(
        self, plan: MotionPlan, cancellation_token: ExecutionCancellationToken | None
    ) -> bool:
        """Execute the full planned motion, honoring cancellation."""


class UnitreeCommandBackendError(CodedError):
    """Raised when a Unitree mapping is unsupported or cannot be dispatched."""


@dataclass(frozen=True, slots=True)
class FakeUnitreeCall:
    """One recorded high-level operation; no SDK object is retained."""

    operation: UnitreeCommandOperation
    parameters: object | None = None


class FakeUnitreeCommandClient:
    """Inert client double that records posture calls and injects failures."""

    def __init__(
        self,
        *,
        fail_initialize: bool = False,
        fail_operation: UnitreeCommandOperation | None = None,
        operation_result: bool = True,
    ) -> None:
        self._fail_initialize = fail_initialize
        self._fail_operation = fail_operation
        self._operation_result = operation_result
        self._initialized = False
        self.calls: list[FakeUnitreeCall] = []

    @property
    def initialized(self) -> bool:
        """Expose lifecycle state for deterministic tests."""
        return self._initialized

    def initialize(self) -> None:
        """Initialize only in memory."""
        if self._fail_initialize:
            raise UnitreeCommandBackendError(
                "configured fake Unitree client initialization failure"
            )
        self._initialized = True

    def sit(self) -> bool:
        """Record the official Sit-shaped operation without executing it."""
        return self._record(UnitreeCommandOperation.SIT)

    def stand_up(self) -> bool:
        """Record the official StandUp-shaped operation without executing it."""
        return self._record(UnitreeCommandOperation.STAND_UP)

    def execute_motion(self, plan: MotionPlan) -> bool:
        """Record a planned motion without converting or executing it."""
        return self._record(UnitreeCommandOperation.MOVE, plan)

    def shutdown(self) -> None:
        """Shutdown only the in-memory fake client."""
        self._initialized = False

    def _record(
        self,
        operation: UnitreeCommandOperation,
        parameters: object | None = None,
    ) -> bool:
        if not self._initialized:
            raise UnitreeCommandBackendError("fake Unitree client is not initialized")
        if self._fail_operation is operation:
            raise UnitreeCommandBackendError(
                f"configured fake Unitree client failure for {operation.value}"
            )
        self.calls.append(FakeUnitreeCall(operation, parameters))
        return self._operation_result


@dataclass(frozen=True, slots=True)
class OpenMotionActions:
    """Open trial action timing; posture/preset completion has no SDK signal.

    The SDK reports no posture or preset completion, so the backend waits a
    configured fixed settle time after each and then calls ``BalanceStand`` so
    a following ``Move`` is accepted.
    """

    waiter: ActionWaiter
    posture_settle_seconds: float
    preset_settle_seconds: float
    preset_methods: Mapping[str, str]
    guard: OpenMotionGuard
    # A PRESET that failed may still be running on the Robot (a client timeout or a server-side
    # overtime says nothing about the Robot).  The next physical command waits until this long
    # after the failure.  0 disables the hold.
    preset_failure_hold_seconds: float = 10.0
    # PRESET/POSTURE sent right after MOVE/TURN are rejected by the SDK while the Robot is
    # still stopping (2026-11-11: HELLO failed 0.1 s after StopMove).  Wait this long, counted
    # from the end of the motion, before the next PRESET/POSTURE.  0 disables the wait.
    settle_before_action_seconds: float = 2.0
    # After MOVE/TURN the SDK did not complete the next PRESET (2026-11-11 17:09: Hello was
    # accepted, then BalanceStand failed 5 s later).  So a PRESET that follows a motion first takes
    # the base stance (BalanceStand), waits this long, then sends the PRESET.  0 disables.
    balance_before_preset_settle_seconds: float = 2.0
    clock: Callable[[], float] = time.monotonic
    # Optional read-only speed source (m/s, ``None`` = unknown).  When wired it replaces the
    # fixed wait: poll until the Robot is below the threshold (see SETTLE_* constants).
    speed_probe: Callable[[], float | None] | None = None


class UnitreeCommandBackend(HardwareCommandPort):
    """Map only explicitly safe protocol cases to a client abstraction.

    WAIT and program STOP are handled at the execution layer and do not call a
    Unitree client.  Poppy MOVE and TURN are not directly mapped because the
    official high-level operation uses velocity-shaped arguments, while Poppy
    supplies distance and angle semantics.  PRESET is intentionally unsupported.
    """

    _SUPPORTED_COMMANDS = frozenset({CommandType.WAIT, CommandType.POSTURE, CommandType.STOP})

    def __init__(
        self,
        client: UnitreeCommandClient,
        *,
        motion_strategy: MotionExecutionStrategy | None = None,
        sleeper: MotionSleeper | None = None,
        trial_guard: TrialGuard | None = None,
        open_actions: OpenMotionActions | None = None,
    ) -> None:
        self._client = client
        self._motion_strategy = motion_strategy
        self._sleeper = sleeper
        self._trial_guard = trial_guard
        self._open_actions = open_actions
        self._last_motion_ended_at: float | None = None
        self._hold_until: float | None = None
        self._initialized = False

    @property
    def initialized(self) -> bool:
        """Expose backend lifecycle state for tests and future wiring."""
        return self._initialized

    def initialize(self) -> None:
        """Initialize the injected client; no SDK is loaded here."""
        self._client.initialize()
        self._initialized = True

    def supports(self, command_type: CommandType) -> bool:
        """Return explicit direct-mapping support only."""
        if command_type in self._SUPPORTED_COMMANDS:
            return True
        if command_type is CommandType.PRESET:
            return self._open_actions is not None
        return (
            command_type in {CommandType.MOVE, CommandType.TURN}
            and self._motion_strategy is not None
            and self._motion_strategy.configured
            and (self._sleeper is not None or self._streaming_motion is not None)
        )

    @property
    def _streaming_motion(self) -> StreamingMotion | None:
        """Return a client method that owns motion timing, when provided."""
        method = getattr(self._client, "execute_motion_with_cancellation", None)
        return method if callable(method) else None

    def preflight(self, intent: HardwareCommandIntent) -> None:
        """Plan motion commands before the executor dispatches any command."""
        if intent.type in {CommandType.MOVE, CommandType.TURN}:
            if not self.supports(intent.type):
                raise UnitreeCommandBackendError(
                    f"Unitree command mapping is unsupported for {intent.type.value}"
                )
            assert self._motion_strategy is not None
            self._motion_strategy.plan(intent)

    def dispatch(self, intent: HardwareCommandIntent) -> bool:
        return self._dispatch(intent, None)

    def dispatch_with_cancellation(
        self, intent: HardwareCommandIntent, cancellation_token: ExecutionCancellationToken
    ) -> bool:
        """Dispatch while allowing a planned wait to be interrupted."""
        cancellation_token.raise_if_cancelled()
        return self._dispatch(intent, cancellation_token)

    def _dispatch(
        self,
        intent: HardwareCommandIntent,
        cancellation_token: ExecutionCancellationToken | None,
    ) -> bool:
        """Dispatch an intent to the client or reject it without fallback."""
        if not self._initialized:
            raise UnitreeCommandBackendError("Unitree command backend is not initialized")
        if not self.supports(intent.type):
            raise UnitreeCommandBackendError(
                f"Unitree command mapping is unsupported for {intent.type.value}"
            )
        if intent.type is CommandType.WAIT:
            if self._open_actions is not None:
                if not isinstance(intent.parameters, WaitParameters):
                    raise UnitreeCommandBackendError("WAIT intent does not have typed parameters")
                self._open_actions.waiter(intent.parameters.duration_seconds, cancellation_token)
            return False
        if intent.type is CommandType.STOP:
            return True
        self._wait_for_failure_hold(cancellation_token)
        if intent.type is CommandType.PRESET:
            self._dispatch_preset(intent, cancellation_token)
            return False
        if intent.type in {CommandType.MOVE, CommandType.TURN}:
            try:
                self._dispatch_motion(intent, cancellation_token)
            finally:
                self._note_motion_ended()
            return False
        if not isinstance(intent.parameters, PostureParameters):
            raise UnitreeCommandBackendError("POSTURE intent does not have typed parameters")
        if self._open_actions is not None:
            self._dispatch_open_posture(intent.parameters.posture, cancellation_token)
            return False
        if intent.parameters.posture is Posture.SIT:
            result = self._client.sit()
        else:
            result = self._client.stand_up()
        if result is not True:
            raise UnitreeCommandBackendError(
                f"Unitree client reported failure for {intent.parameters.posture.value}",
                failure_code=FailureCode.SDK_REJECTED,
            )
        return False

    def _dispatch_motion(
        self,
        intent: HardwareCommandIntent,
        cancellation_token: ExecutionCancellationToken | None,
    ) -> None:
        """MOVE/TURN: stream through the client, or fall back to the legacy single call."""
        # An injected sleeper keeps the legacy single-call timing; otherwise
        # the client must stream the motion and own its duration.
        streaming = self._streaming_motion if self._sleeper is None else None
        if self._motion_strategy is not None and streaming is not None:
            self._dispatch_streaming_motion(
                self._motion_strategy.plan(intent), streaming, cancellation_token
            )
            return
        if self._motion_strategy is None or self._sleeper is None:
            raise UnitreeCommandBackendError(
                f"Unitree command mapping is unsupported for {intent.type.value}"
            )
        plan = self._motion_strategy.plan(intent)
        result = self._client.execute_motion(plan)
        if result is not True:
            raise UnitreeCommandBackendError(
                f"Unitree client reported failure for {intent.type.value}",
                failure_code=FailureCode.SDK_REJECTED,
            )
        self._sleeper.sleep(plan.duration_seconds, cancellation_token)

    def _note_motion_ended(self) -> None:
        """Remember when the last MOVE/TURN ended, whatever its outcome (StopMove ran)."""
        if self._open_actions is not None:
            self._last_motion_ended_at = self._open_actions.clock()

    def _settle_before_action(
        self, action: str, cancellation_token: ExecutionCancellationToken | None
    ) -> None:
        """Let the Robot finish stopping before a PRESET/POSTURE that follows MOVE/TURN.

        Time between the motion end and now (for example a WAIT block) counts as settled.
        Nothing is sent to the Robot here, so a cancel during the wait needs no lock.
        """
        actions = self._open_actions
        ended_at = self._last_motion_ended_at
        if actions is None or ended_at is None:
            return
        if actions.speed_probe is not None:
            self._settle_by_speed(action, actions, ended_at, cancellation_token)
        else:
            remaining = actions.settle_before_action_seconds - (actions.clock() - ended_at)
            if remaining > 0:
                actions.waiter(remaining, cancellation_token)
                self._log_settle(action, "SETTLED", remaining)
        self._last_motion_ended_at = None

    def _settle_by_speed(
        self,
        action: str,
        actions: OpenMotionActions,
        ended_at: float,
        cancellation_token: ExecutionCancellationToken | None,
    ) -> None:
        probe = actions.speed_probe
        assert probe is not None
        while True:
            elapsed = actions.clock() - ended_at
            if elapsed + _SETTLE_CLOCK_TOLERANCE_SECONDS >= SETTLE_MIN_SECONDS:
                speed = probe()
                if speed is not None and abs(speed) < SETTLE_SPEED_THRESHOLD_METERS_PER_SECOND:
                    self._log_settle(action, "SETTLED", elapsed)
                    return
            if elapsed + _SETTLE_CLOCK_TOLERANCE_SECONDS >= SETTLE_MAX_SECONDS:
                log_event(
                    logger,
                    logging.WARNING,
                    EXECUTION_PHYSICAL_SETTLE,
                    action=action,
                    execution_status="MAX_WAIT_EXCEEDED",
                    elapsed_seconds=elapsed,
                    duration_seconds=SETTLE_MAX_SECONDS,
                )
                return
            actions.waiter(SETTLE_POLL_SECONDS, cancellation_token)

    def _log_settle(self, action: str, status: str, seconds: float) -> None:
        log_event(
            logger,
            logging.INFO,
            EXECUTION_PHYSICAL_SETTLE,
            action=action,
            execution_status=status,
            elapsed_seconds=seconds,
        )

    def _dispatch_open_posture(
        self, posture: Posture, cancellation_token: ExecutionCancellationToken | None
    ) -> None:
        """SIT = Sit + settle.  STAND after SIT = RiseSit + settle; otherwise
        StandUp + settle + BalanceStand.

        ``RiseSit`` after ``Sit`` follows the SDK example
        (unitree_sdk2py/test/client/sport_client_example.py:72, :81).
        """
        actions = self._open_actions
        assert actions is not None
        self._settle_before_action(posture.value, cancellation_token)
        rise_from_sit = posture is Posture.STAND and actions.guard.sitting()
        if posture is Posture.SIT:
            operations: tuple[str, ...] = ("Sit",)
        elif rise_from_sit:
            operations = ("RiseSit",)
        else:
            operations = ("StandUp", "BalanceStand")
        self._log_action_started(posture.value, operations)
        try:
            if posture is Posture.SIT:
                actions.guard.note_sit_requested()
                self._require_client_ok(self._client.sit(), "Sit")
                actions.waiter(actions.posture_settle_seconds, cancellation_token)
            elif rise_from_sit:
                self._require_client_ok(self._rise_sit(), "RiseSit")
                actions.waiter(actions.posture_settle_seconds, cancellation_token)
                actions.guard.note_stand_completed()
            else:
                self._require_client_ok(self._client.stand_up(), "StandUp")
                actions.waiter(actions.posture_settle_seconds, cancellation_token)
                self._require_client_ok(self._balance_stand(), "BalanceStand")
                actions.guard.note_stand_completed()
        except ExecutionCancelledError:
            self._log_action_finished(posture.value, "CANCELLED")
            raise
        except Exception as exc:
            actions.guard.lock(f"{posture.value} outcome unknown: {safe_exception_type(exc)}")
            self._log_action_finished(posture.value, "FAILED", exc)
            raise
        self._log_action_finished(posture.value, "COMPLETED")

    def _dispatch_preset(
        self, intent: HardwareCommandIntent, cancellation_token: ExecutionCancellationToken | None
    ) -> None:
        """Allow-listed preset + settle + BalanceStand; unknown codes are rejected."""
        actions = self._open_actions
        if actions is None or not isinstance(intent.parameters, PresetParameters):
            raise UnitreeCommandBackendError("PRESET is unsupported")
        code = intent.parameters.preset_code
        method_name = actions.preset_methods.get(code)
        preset = getattr(self._client, "preset", None)
        if method_name is None or not callable(preset):
            raise UnitreeCommandBackendError("PRESET code is not mapped")
        after_motion = self._last_motion_ended_at is not None
        self._settle_before_action(code, cancellation_token)
        rebalance = after_motion and actions.balance_before_preset_settle_seconds > 0
        operations = (
            ("BalanceStand", method_name, "BalanceStand")
            if rebalance
            else (method_name, "BalanceStand")
        )
        self._log_action_started(code, operations)
        try:
            if rebalance:
                self._require_client_ok(self._balance_stand(), "BalanceStand")
                actions.waiter(actions.balance_before_preset_settle_seconds, cancellation_token)
            self._require_client_ok(preset(method_name), method_name)
            actions.waiter(actions.preset_settle_seconds, cancellation_token)
            self._require_client_ok(self._balance_stand(), "BalanceStand")
        except ExecutionCancelledError:
            self._log_action_finished(code, "CANCELLED")
            raise
        except Exception as exc:
            actions.guard.lock(f"PRESET {code} outcome unknown: {safe_exception_type(exc)}")
            if actions.preset_failure_hold_seconds > 0:
                self._hold_until = actions.clock() + actions.preset_failure_hold_seconds
            self._log_action_finished(code, "FAILED", exc)
            raise
        self._log_action_finished(code, "COMPLETED")

    def _wait_for_failure_hold(self, cancellation_token: ExecutionCancellationToken | None) -> None:
        """Do not send a physical command while a failed PRESET may still be running.

        Nothing is sent to the Robot here, so a cancel during the wait needs no lock.
        """
        actions = self._open_actions
        hold_until = self._hold_until
        if actions is None or hold_until is None:
            return
        remaining = hold_until - actions.clock()
        if remaining > 0:
            actions.waiter(remaining, cancellation_token)
        self._hold_until = None

    def _rise_sit(self) -> object:
        rise_sit = getattr(self._client, "rise_sit", None)
        if not callable(rise_sit):
            raise UnitreeCommandBackendError("Unitree client does not provide RiseSit")
        return rise_sit()

    def _balance_stand(self) -> object:
        balance_stand = getattr(self._client, "balance_stand", None)
        if not callable(balance_stand):
            raise UnitreeCommandBackendError("Unitree client does not provide BalanceStand")
        return balance_stand()

    @staticmethod
    def _require_client_ok(result: object, operation: str) -> None:
        if result is not True:
            raise UnitreeCommandBackendError(
                f"Unitree client reported failure for {operation}",
                failure_code=FailureCode.SDK_REJECTED,
            )

    def _log_action_started(self, action: str, operations: tuple[str, ...]) -> None:
        log_event(
            logger,
            logging.INFO,
            EXECUTION_PHYSICAL_ACTION_STARTED,
            action=action,
            sdk_operations=",".join(operations),
        )

    def _log_action_finished(
        self, action: str, status: str, exc: BaseException | None = None
    ) -> None:
        log_event(
            logger,
            logging.ERROR if status == "FAILED" else logging.INFO,
            EXECUTION_PHYSICAL_ACTION_FINISHED,
            action=action,
            execution_status=status,
            error_type=safe_exception_type(exc) if exc is not None else None,
        )

    def _dispatch_streaming_motion(
        self,
        plan: MotionPlan,
        streaming: StreamingMotion,
        cancellation_token: ExecutionCancellationToken | None,
    ) -> None:
        """Let the client own the motion duration; lock the trial on unknown outcomes."""
        trial = self._trial_guard.snapshot() if self._trial_guard is not None else None
        log_event(
            logger,
            logging.INFO,
            EXECUTION_PHYSICAL_TURN_STARTED,
            command_type=plan.command_type.value,
            direction=plan.direction.value,
            angle_degrees=plan.magnitude if plan.command_type is CommandType.TURN else None,
            distance_meters=plan.magnitude if plan.command_type is CommandType.MOVE else None,
            duration_seconds=plan.duration_seconds,
            trial_state=trial.state.value if trial is not None else None,
            trial_commands_used=trial.commands_used if trial is not None else None,
            trial_commands_max=trial.commands_max if trial is not None else None,
            approval_ref=trial.approval_ref if trial is not None else None,
        )
        try:
            result = streaming(plan, cancellation_token)
            if result is not True:
                raise UnitreeCommandBackendError(
                    f"Unitree client reported failure for {plan.command_type.value}",
                    failure_code=FailureCode.SDK_REJECTED,
                )
        except ExecutionCancelledError:
            self._log_motion_finished(plan, "CANCELLED")
            raise
        except Exception as exc:
            if self._open_actions is not None:
                self._open_actions.guard.lock(
                    f"{plan.command_type.value} outcome unknown: {safe_exception_type(exc)}"
                )
            if self._trial_guard is not None:
                self._trial_guard.lock(f"{plan.command_type.value} outcome unknown")
                log_event(
                    logger,
                    logging.ERROR,
                    EXECUTION_PHYSICAL_TRIAL_LOCKED,
                    command_type=plan.command_type.value,
                    error_type=safe_exception_type(exc),
                )
            self._log_motion_finished(plan, "FAILED")
            raise
        self._log_motion_finished(plan, "COMPLETED")

    def _log_motion_finished(self, plan: MotionPlan, status: str) -> None:
        trace = getattr(self._client, "last_motion_trace", None)
        trial = self._trial_guard.snapshot() if self._trial_guard is not None else None
        command = getattr(trace, "command", None)
        log_event(
            logger,
            logging.INFO if status != "FAILED" else logging.ERROR,
            EXECUTION_PHYSICAL_TURN_FINISHED,
            execution_status=status,
            command_type=plan.command_type.value,
            direction=plan.direction.value,
            angle_degrees=plan.magnitude if plan.command_type is CommandType.TURN else None,
            distance_meters=plan.magnitude if plan.command_type is CommandType.MOVE else None,
            vx=getattr(command, "vx", None),
            vyaw=getattr(command, "vyaw", None),
            duration_seconds=plan.duration_seconds,
            elapsed_seconds=getattr(trace, "elapsed_seconds", None),
            achieved_magnitude=getattr(trace, "achieved_magnitude", None),
            start_mode=getattr(trace, "start_mode", None),
            start_gait_type=getattr(trace, "start_gait_type", None),
            move_calls=getattr(trace, "move_calls", None),
            stop_move_calls=getattr(trace, "stop_move_calls", None),
            stop_move_successes=getattr(trace, "stop_move_successes", None),
            trial_state=trial.state.value if trial is not None else None,
            trial_commands_used=trial.commands_used if trial is not None else None,
            trial_commands_max=trial.commands_max if trial is not None else None,
            approval_ref=trial.approval_ref if trial is not None else None,
        )

    def shutdown(self) -> None:
        """Shutdown the injected client without synthesizing a stop command."""
        try:
            self._client.shutdown()
        finally:
            self._initialized = False


__all__ = [
    "ActionWaiter",
    "OpenMotionActions",
    "FakeUnitreeCall",
    "FakeUnitreeCommandClient",
    "UnitreeCommandBackend",
    "UnitreeCommandBackendError",
    "UnitreeCommandClient",
    "UnitreeCommandOperation",
]
