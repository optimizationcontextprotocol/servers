"""OR-Tools routing under one set of names, on OR-Tools 9.15 or 10.

OR-Tools 10 moved routing to `ortools.routing.python` with snake_case names and dropped `pywrapcp`. Its only release so
far, 10.0.0rc1, has no Linux arm64 wheels, so this server uses 10 on Python 3.15 (which only it supports) and 9.15
on 3.12 to 3.14. The server is written against 10's names; on 9.15 they are mapped to pywrapcp's CamelCase ones.
Delete this module once a 10.x release has wheels for every platform the server is built for.
"""

from __future__ import annotations

from typing import Any

try:
    from ortools.routing import enums_pb2
    from ortools.routing.python import routing as _routing

    IndexManager = _routing.IndexManager
    Model = _routing.Model
    default_routing_search_parameters = _routing.default_routing_search_parameters

    def solver(model: Any) -> Any:
        """The constraint solver under a routing model."""
        return model.solver

except ImportError:  # OR-Tools 9.15
    from ortools.constraint_solver import pywrapcp
    from ortools.constraint_solver import routing_enums_pb2 as enums_pb2

    _PLAIN = (int, float, bool, str, type(None))

    class _Named:
        """A pywrapcp object answering to OR-Tools 10's names: `cumul_var` calls `CumulVar`."""

        def __init__(self, wrapped: Any) -> None:
            self._wrapped = wrapped

        def set_allowed_vehicles_for_index(self, vehicles: list[int], index: int) -> None:
            # 9.15's binding of SetAllowedVehiclesForIndex rejects every list; restrict VehicleVar (-1: unassigned).
            self._wrapped.VehicleVar(index).SetValues([-1, *vehicles])

        def __getattr__(self, name: str) -> Any:
            camel = "".join(part.capitalize() for part in name.split("_"))
            attribute = getattr(self._wrapped, camel, None) or getattr(self._wrapped, name)
            if not callable(attribute):
                return attribute

            def call(*args: Any) -> Any:
                result = attribute(*[a._wrapped if type(a) is _Named else a for a in args])
                if type(result) in _PLAIN or not hasattr(result, "this"):
                    return result
                return _Named(result)

            # Kept on the object, so the next call skips __getattr__: reading a plan calls these thousands of times.
            self.__dict__[name] = call
            return call

    def IndexManager(*args: Any) -> Any:  # noqa: N802 (OR-Tools 10's name)
        return _Named(pywrapcp.RoutingIndexManager(*args))

    def Model(manager: Any) -> Any:  # noqa: N802 (OR-Tools 10's name)
        return _Named(pywrapcp.RoutingModel(manager._wrapped))

    default_routing_search_parameters = pywrapcp.DefaultRoutingSearchParameters

    def solver(model: Any) -> Any:
        """The constraint solver under a routing model."""
        return model.solver()


__all__ = ["IndexManager", "Model", "default_routing_search_parameters", "enums_pb2", "solver"]
