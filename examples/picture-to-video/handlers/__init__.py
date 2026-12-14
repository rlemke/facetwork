"""Picture-to-video handlers: registration aggregator.

`fw runner start --example picture-to-video` looks for these names, so they are
re-exported here from the submodule.
"""

__all__ = [
    "register_all_handlers",
    "register_all_registry_handlers",
]


def register_all_handlers(poller) -> None:
    """Register every facet with an AgentPoller."""
    from .p2v_handlers import register_p2v_handlers

    register_p2v_handlers(poller)


def register_all_registry_handlers(runner) -> None:
    """Register every facet with a RegistryRunner."""
    from .p2v_handlers import register_handlers

    register_handlers(runner)
