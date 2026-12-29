import ast
from collections.abc import Iterator
from importlib.util import resolve_name
from pathlib import Path


def imports(folder: str) -> Iterator[tuple[str, str]]:
    """Every module imported under `folder`, with where it is imported."""
    for path in Path(folder).rglob("*.py"):
        package = ".".join(path.parent.parts)
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, ast.Import):
                modules = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom):
                base = resolve_name("." * node.level + (node.module or ""), package)
                modules = [f"{base}.{alias.name}" for alias in node.names]
            else:
                continue
            for module in modules:
                yield f"{path}:{node.lineno}", module


def within(module: str, *packages: str) -> bool:
    return any(
        module == package or module.startswith(package + ".") for package in packages
    )


def test_runtime_depends_only_on_lower_layers() -> None:
    forbidden = {"harness", "hands", "model", "app"}
    for where, module in imports("dqx/runtime"):
        root, _, rest = module.partition(".")
        assert root != "dqx" or rest.split(".")[0] not in forbidden, (
            f"{where} imports {module}"
        )


def test_link_imports_nothing_from_the_rest_of_dqx() -> None:
    for where, module in imports("dqx/link"):
        assert not within(module, "dqx") or within(module, "dqx.link"), (
            f"{where} imports {module}"
        )


def test_mac_program_imports_only_the_link_and_crash_points_from_dqx() -> None:
    for where, module in imports("computer/mac"):
        assert not within(module, "dqx") or within(
            module, "dqx.link", "dqx.runtime.crash"
        ), f"{where} imports {module}"


def test_extensions_use_public_transactions_and_event_access() -> None:
    import re

    sql = re.compile(
        r"\b(?:from|into|update|join|delete\s+from)\s+[`\[\"]?(?:turns|signals|events|tool_runs|interactions)\b",
        re.IGNORECASE,
    )
    for root in ("dqx", "evals"):
        for path in Path(root).rglob("*.py"):
            if "runtime" in path.parts:
                continue
            for node in ast.walk(ast.parse(path.read_text())):
                if isinstance(node, ast.Attribute) and node.attr.startswith("_"):
                    assert ast.unparse(node.value).split(".")[-1] != "store", (
                        f"{path}:{node.lineno}"
                    )
                if (
                    isinstance(node, ast.Constant)
                    and isinstance(node.value, str)
                    and re.search(
                        r"\b(SELECT|INSERT|DELETE|UPDATE)\b", node.value, re.IGNORECASE
                    )
                ):
                    assert not sql.search(node.value), f"{path}:{node.lineno}"
