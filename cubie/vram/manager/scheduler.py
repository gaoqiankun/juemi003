from __future__ import annotations

import threading
from dataclasses import dataclass, replace
from typing import Any, Mapping

from cubie.vram.manager.backend import (
    Backend,
    BackendAllocation,
    BackendError,
    BackendOOMError,
)
from cubie.vram.manager.demand import ModelDemandCalculator, resolve_demand
from cubie.vram.manager.planner import plan_placement
from cubie.vram.manager.simulation import apply_decision, device_used_mb, release_lease
from cubie.vram.manager.types import (
    AllocationRequest,
    DeviceState,
    ModelResidency,
    PlacementDecision,
    ProviderDemand,
    ResidencyState,
    normalize_mb,
    normalize_model_id,
)


@dataclass(frozen=True, slots=True)
class DeviceProbe:
    device_id: str
    total_mb: int
    free_mb: int
    observed_used_mb: int
    ledger_used_mb: int
    previous_external_mb: int
    external_mb: int
    drift_mb: int


@dataclass(frozen=True, slots=True)
class AcquireResult:
    demand: ProviderDemand
    request: AllocationRequest
    decision: PlacementDecision
    inference_allocation_id: str | None
    probes: tuple[DeviceProbe, ...]

    @property
    def accepted(self) -> bool:
        return not self.decision.is_rejected


@dataclass(frozen=True, slots=True)
class OOMRecoveryResult:
    model_id: str
    device_id: str
    previous_inference_mb: int
    target_inference_mb: int
    previous_allocation_id: str
    inference_allocation_id: str
    evicted_model_ids: tuple[str, ...]
    probes: tuple[DeviceProbe, ...]


@dataclass(frozen=True, slots=True)
class _ActiveInference:
    allocation_id: str
    inference_mb: int
    oom_retry_used: bool = False


class ActiveLeaseError(RuntimeError):
    pass


class ResidentManagerExecutionError(RuntimeError):
    pass


class ResidentManager:
    def __init__(
        self,
        backend: Backend,
        demand_calculator: ModelDemandCalculator,
        *,
        model_factory: Any | None = None,
        reserved_mb: int = 0,
    ) -> None:
        self._backend = backend
        self._demand_calculator = demand_calculator
        self._model_factory = model_factory
        self._reserved_mb = max(int(reserved_mb), 0)
        self._lock = threading.RLock()
        self._tick = 0
        self._models: dict[str, object] = {}
        self._active: dict[str, _ActiveInference] = {}
        self._residencies: list[ModelResidency] = []
        self._devices = {
            device.device_id: DeviceState(
                device.device_id,
                device.total_mb,
                reserved_mb=self._reserved_mb,
            )
            for device in backend.list_devices()
        }
        self.refresh_probes()

    def acquire(
        self,
        model_id: str,
        options: Mapping[str, object] | None = None,
    ) -> AcquireResult:
        model_key = normalize_model_id(model_id)
        with self._lock:
            if model_key in self._active:
                raise ActiveLeaseError(
                    f"model {model_key!r} already has an active inference lease"
                )

            probes = self.refresh_probes()
            demand = resolve_demand(self._demand_calculator, model_key, options or {})
            request = AllocationRequest.from_demand(demand)
            decision = plan_placement(
                devices=tuple(self._devices.values()),
                residencies=tuple(self._residencies),
                request=request,
            )
            if decision.is_rejected:
                return AcquireResult(demand, request, decision, None, probes)

            inference = self._execute_decision(decision, request)
            self._tick += 1
            devices, residencies = apply_decision(
                devices=tuple(self._devices.values()),
                residencies=tuple(self._residencies),
                request=request,
                decision=decision,
                tick=self._tick,
            )
            self._replace_state(devices, residencies)
            self._active[model_key] = _ActiveInference(
                inference.allocation_id,
                request.inference_mb,
            )
            return AcquireResult(
                demand,
                request,
                decision,
                inference.allocation_id,
                self.refresh_probes(),
            )

    def release(self, model_id: str) -> bool:
        model_key = normalize_model_id(model_id)
        with self._lock:
            active = self._active.get(model_key)
            if active is None:
                self.refresh_probes()
                return False

            self._backend.release_inference(active.allocation_id)
            self._active.pop(model_key)
            self._tick += 1
            devices, residencies = release_lease(
                devices=tuple(self._devices.values()),
                residencies=tuple(self._residencies),
                model_id=model_key,
                inference_mb=active.inference_mb,
                tick=self._tick,
            )
            self._replace_state(devices, residencies)
            self.refresh_probes()
            return True

    def handle_inference_oom(
        self,
        model_id: str,
        *,
        target_mb: int | None = None,
        bump_factor: float = 1.5,
    ) -> OOMRecoveryResult:
        model_key = normalize_model_id(model_id)
        with self._lock:
            active = self._active.get(model_key)
            if active is None:
                raise ActiveLeaseError(
                    f"model {model_key!r} has no active inference lease"
                )
            if active.oom_retry_used:
                raise ResidentManagerExecutionError(
                    f"model {model_key!r} already used its inference OOM retry"
                )
            residency = self._resident(model_key)
            if residency is None:
                raise ResidentManagerExecutionError(
                    f"model {model_key!r} has no resident weight to retry"
                )
            self.refresh_probes()
            device_id = residency.device_id
            current_inference_mb = normalize_mb(active.inference_mb, minimum=0)
            if target_mb is None:
                factor = bump_factor if bump_factor > 1.0 else 1.5
                target = max(
                    int(round(current_inference_mb * factor)),
                    current_inference_mb + 1 if current_inference_mb > 0 else 1,
                )
            else:
                target = normalize_mb(target_mb, minimum=0)
            self._empty_cache(device_id)
            evicted = self._evict_idle_peers_on_device(
                device_id=device_id,
                requester_model_id=model_key,
            )
            previous_allocation_id = active.allocation_id
            self._backend.release_inference(previous_allocation_id)
            try:
                inference = self._backend.allocate_inference(
                    model_key,
                    device_id,
                    target,
                )
            except BackendError as exc:
                self._active.pop(model_key, None)
                self._tick += 1
                self._replace_active_inference_state(
                    model_id=model_key,
                    device_id=device_id,
                    previous_inference_mb=active.inference_mb,
                    next_inference_mb=0,
                    residency_state=ResidencyState.RESIDENT_IDLE,
                    tick=self._tick,
                )
                self.refresh_probes()
                raise ResidentManagerExecutionError(
                    "backend failed while recovering inference OOM "
                    f"for {model_key!r}"
                ) from exc
            self._tick += 1
            self._active[model_key] = _ActiveInference(
                inference.allocation_id,
                target,
                oom_retry_used=True,
            )
            self._replace_active_inference_state(
                model_id=model_key,
                device_id=device_id,
                previous_inference_mb=active.inference_mb,
                next_inference_mb=target,
                residency_state=ResidencyState.RESIDENT_BUSY,
                tick=self._tick,
            )
            return OOMRecoveryResult(
                model_id=model_key,
                device_id=device_id,
                previous_inference_mb=active.inference_mb,
                target_inference_mb=target,
                previous_allocation_id=previous_allocation_id,
                inference_allocation_id=inference.allocation_id,
                evicted_model_ids=evicted,
                probes=self.refresh_probes(),
            )

    def refresh_probes(self) -> tuple[DeviceProbe, ...]:
        with self._lock:
            probes: list[DeviceProbe] = []
            next_devices: dict[str, DeviceState] = {}
            for device_id, device in self._devices.items():
                memory = self._backend.memory_info(device_id)
                ledger_used = device_used_mb(device, self._residencies)
                expected_used = device.reserved_mb + ledger_used + device.external_mb
                observed_used = memory.used_mb
                external = max(observed_used - device.reserved_mb - ledger_used, 0)
                probes.append(
                    DeviceProbe(
                        device_id=device_id,
                        total_mb=memory.total_mb,
                        free_mb=memory.free_mb,
                        observed_used_mb=observed_used,
                        ledger_used_mb=ledger_used,
                        previous_external_mb=device.external_mb,
                        external_mb=external,
                        drift_mb=observed_used - expected_used,
                    )
                )
                next_devices[device_id] = DeviceState(
                    device_id,
                    memory.total_mb,
                    reserved_mb=device.reserved_mb,
                    external_mb=external,
                    inference_mb=device.inference_mb,
                )
            self._devices = next_devices
            return tuple(probes)
    @property
    def devices(self) -> tuple[DeviceState, ...]:
        with self._lock:
            return tuple(self._devices.values())

    @property
    def residencies(self) -> tuple[ModelResidency, ...]:
        with self._lock:
            return tuple(self._residencies)

    @property
    def active_model_ids(self) -> tuple[str, ...]:
        with self._lock:
            return tuple(sorted(self._active))

    def _execute_decision(
        self,
        decision: PlacementDecision,
        request: AllocationRequest,
    ) -> BackendAllocation:
        target = decision.target_device_id
        if target is None:
            raise ResidentManagerExecutionError("accepted decision has no target")
        requester_payload = self._model_payload(request.model_id)
        released: list[ModelResidency] = []
        restore_residencies = current = None
        loaded_requester = False
        inference: BackendAllocation | None = None
        try:
            for residency in self._evicted_residencies(decision):
                self._backend.release_weight(residency.model_id)
                # Mirror real ModelWorker.unload: the pipeline object reference
                # is dropped so the evicted model leaves host RAM too. Without
                # this pop the scheduler held the .to("cpu") fall-back forever
                # and host RSS grew without bound across evictions.
                self._models.pop(residency.model_id, None)
                released.append(residency)
            current = self._resident(request.model_id)
            if current is not None and current.device_id != target:
                self._backend.release_weight(request.model_id)
                # Migrating across devices drops the previous resident; the new
                # device gets a fresh payload below (matches real-flow
                # ``from_pretrained`` re-load semantics).
                self._models.pop(request.model_id, None)
                requester_payload = self._model_payload(request.model_id)
                released.append(current)
            if current is None or current.device_id != target:
                try:
                    self._backend.load_weight(
                        request.model_id,
                        target,
                        request.weight_mb,
                        payload=requester_payload,
                    )
                except BackendOOMError:
                    self._empty_cache(target)
                    released_ids = {residency.model_id for residency in released}
                    candidates = {
                        r.model_id: r
                        for r in self._residencies
                        if r.device_id == target and r.model_id not in released_ids
                    }
                    restore_residencies = list(self._residencies)
                    evicted = self._evict_idle_peers_on_device(
                        device_id=target,
                        requester_model_id=request.model_id,
                    )
                    released.extend(
                        candidates[item] for item in evicted if item in candidates
                    )
                    self._backend.load_weight(
                        request.model_id,
                        target,
                        request.weight_mb,
                        payload=requester_payload,
                    )
                loaded_requester = True
            inference = self._backend.allocate_inference(
                request.model_id,
                target,
                request.inference_mb,
            )
            return inference
        except BackendError as exc:
            self._rollback_execution(request, inference, loaded_requester, released)
            if restore_residencies is not None:
                self._residencies = restore_residencies
            if not loaded_requester and current is None:
                self._models.pop(request.model_id, None)
            raise ResidentManagerExecutionError(
                f"backend failed while acquiring {request.model_id!r}"
            ) from exc

    def _rollback_execution(
        self,
        request: AllocationRequest,
        inference: BackendAllocation | None,
        loaded_requester: bool,
        released: list[ModelResidency],
    ) -> None:
        if inference is not None:
            self._backend.release_inference(inference.allocation_id)
        if loaded_requester:
            self._backend.release_weight(request.model_id)
            self._models.pop(request.model_id, None)
        for residency in reversed(released):
            # Evicted/migrated peers were popped from _models above; recreate
            # via factory so rollback reloads a fresh payload (real flow would
            # re-run ``from_pretrained`` here).
            payload = self._model_payload(residency.model_id)
            self._backend.load_weight(
                residency.model_id,
                residency.device_id,
                residency.weight_mb,
                payload=payload,
            )

    def _model_payload(self, model_id: str) -> object | None:
        model_key = normalize_model_id(model_id)
        if self._model_factory is None:
            return None
        if model_key not in self._models:
            self._models[model_key] = self._model_factory.create(model_key)
        return self._models[model_key]

    def _evicted_residencies(
        self,
        decision: PlacementDecision,
    ) -> list[ModelResidency]:
        evicted = set(decision.evict_model_ids)
        target = decision.target_device_id
        return [
            residency
            for residency in self._residencies
            if residency.model_id in evicted and residency.device_id == target
        ]

    def _resident(self, model_id: str) -> ModelResidency | None:
        model_key = normalize_model_id(model_id)
        for residency in self._residencies:
            if residency.model_id == model_key and residency.state.is_resident:
                return residency
        return None

    def _empty_cache(self, device_id: str) -> None:
        empty_cache = getattr(self._backend, "empty_cache", None)
        if callable(empty_cache):
            empty_cache(device_id)

    def _evict_idle_peers_on_device(
        self,
        *,
        device_id: str,
        requester_model_id: str,
    ) -> tuple[str, ...]:
        idle = [
            residency
            for residency in self._residencies
            if residency.device_id == device_id
            and residency.model_id != requester_model_id
            and residency.state is ResidencyState.RESIDENT_IDLE
        ]
        idle.sort(key=lambda residency: (residency.last_used_tick, residency.model_id))
        evicted: list[str] = []
        for residency in idle:
            self._backend.release_weight(residency.model_id)
            self._models.pop(residency.model_id, None)
            evicted.append(residency.model_id)

        if evicted:
            evicted_set = set(evicted)
            self._residencies = [
                residency
                for residency in self._residencies
                if not (
                    residency.device_id == device_id
                    and residency.model_id in evicted_set
                )
            ]
        return tuple(evicted)

    def _replace_active_inference_state(
        self,
        *,
        model_id: str,
        device_id: str,
        previous_inference_mb: int,
        next_inference_mb: int,
        residency_state: ResidencyState,
        tick: int,
    ) -> None:
        self._devices = {
            current_device_id: replace(
                device,
                inference_mb=max(
                    device.inference_mb - previous_inference_mb + next_inference_mb,
                    0,
                ),
            )
            if current_device_id == device_id
            else device
            for current_device_id, device in self._devices.items()
        }
        self._residencies = [
            replace(residency, state=residency_state, last_used_tick=tick)
            if residency.model_id == model_id and residency.device_id == device_id
            else residency
            for residency in self._residencies
        ]

    def _replace_state(
        self,
        devices: list[DeviceState],
        residencies: list[ModelResidency],
    ) -> None:
        self._devices = {device.device_id: device for device in devices}
        self._residencies = residencies
