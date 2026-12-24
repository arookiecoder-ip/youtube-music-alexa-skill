"""Feature fixtures without provider connections or background server startup."""
import ast
from functools import lru_cache
from pathlib import Path


class Runtime:
    """Expose the live fixture mapping to the same factories used by server."""

    def __init__(self, namespace):
        self.__dict__ = namespace


@lru_cache(maxsize=None)
def _core_functions():
    source = Path(__file__).resolve().parents[1] / "server.py"
    return {node.name: compile(ast.Module(body=[node], type_ignores=[]), str(source), "exec")
            for node in ast.parse(source.read_text()).body
            if isinstance(node, ast.FunctionDef) and not node.decorator_list}


def bind_core(namespace, *names):
    """Load only the requested undecorated core helpers into an isolated fixture."""
    for name in names:
        exec(_core_functions()[name], namespace)
