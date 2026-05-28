from __future__ import annotations

import threading
from dataclasses import dataclass
from typing import Any, Mapping

from cubie.vram.manager.backend import Backend, BackendAllocation, BackendError
from cubie.vram.manager.demand import ModelDemandCalculator, resolve_demand
from cubie.vram.manager.planner import plan_placement
from cubie.vram.manager.simulation import apply_decision, device_used_mb, release_lease
from cubie.vram.manager.types import (
    AllocationRequest,
    DeviceState,
    ModelResidency,
    PlacementDecision,
    ProviderDemand,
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
class _ActiveInference:
    allocation_id: str
    inference_mb: int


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

    def _replace_state(
        self,
        devices: list[DeviceState],
        residencies: list[ModelResidency],
    ) -> None:
        self._devices = {device.device_id: device for device in devices}
        self._residencies = residencies
