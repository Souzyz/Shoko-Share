"""Auditor estático acotado de llamadas a reservas de propuestas.

Sigue imports, anotaciones, constructores y alias de objetos/métodos. Solo
descarta un homónimo cuando su tipo es una clase concreta local con su propio
``reserve``. Los receptores no resueltos siguen siendo candidatos que deben
revisarse: una inferencia incompleta jamás oculta una llamada nueva.

No certifica despacho dinámico, monkeypatching ni efectos transaccionales;
estos últimos los prueban los casos de conducta de M2-D3.
"""

from __future__ import annotations

import ast
from dataclasses import dataclass

TARGET = "asuna.storage.repos.proposal_reservations.ProposalReservationsRepo"


@dataclass(frozen=True)
class ReservationCall:
    scope: str
    line: int
    receiver: str
    kind: str


def reservation_calls(source: str, module: str = "fixture") -> list[ReservationCall]:
    tree = ast.parse(source)
    imports: dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            for alias in node.names:
                imports[alias.asname or alias.name] = f"{node.module}.{alias.name}"
        elif isinstance(node, ast.Import):
            for alias in node.names:
                imports[alias.asname or alias.name.split(".")[0]] = (
                    alias.name if alias.asname else alias.name.split(".")[0]
                )
    classes = {node.name: f"{module}.{node.name}" for node in tree.body
               if isinstance(node, ast.ClassDef)}
    symbols = {**imports, **classes}
    # Inherited / protocol methods cannot establish an unrelated concrete type.
    other_types = {classes[node.name] for node in tree.body
                   if isinstance(node, ast.ClassDef) and not node.bases
                   and any(isinstance(method, (ast.FunctionDef, ast.AsyncFunctionDef))
                           and method.name == "reserve" for method in node.body)}
    other_types.discard(TARGET)
    known_types = {TARGET, *classes.values()}
    found: list[ReservationCall] = []

    def expr(node: ast.AST | None, env: dict[str, str]) -> str:
        if isinstance(node, ast.Name):
            return env.get(node.id, "?")
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            try:
                return expr(ast.parse(node.value, mode="eval").body, env)
            except SyntaxError:
                return "?"
        if isinstance(node, ast.Attribute):
            key = ast.unparse(node)
            if key in env:
                return env[key]
            base = expr(node.value, env)
            return f"bound:{base}" if node.attr == "reserve" else f"{base}.{node.attr}"
        if isinstance(node, ast.Call):
            constructor = expr(node.func, env)
            return constructor if constructor in known_types else "?"
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.BitOr):
            # Optional[T] / T | None preserves T, other unions stay unresolved.
            if isinstance(node.right, ast.Constant) and node.right.value is None:
                return expr(node.left, env)
        if isinstance(node, ast.Subscript) and expr(node.value, env) in (
            "typing.Optional", "Optional"
        ):
            return expr(node.slice, env)
        return "?"

    def bind(target: ast.AST, value: ast.AST | None, env: dict[str, str]) -> None:
        if isinstance(target, (ast.Tuple, ast.List)):
            values = value.elts if isinstance(value, (ast.Tuple, ast.List)) else ()
            for index, item in enumerate(target.elts):
                bind(item, values[index] if index < len(values) else None, env)
        elif isinstance(target, (ast.Name, ast.Attribute)):
            env[ast.unparse(target)] = expr(value, env)

    def scan(nodes: list[ast.stmt], env: dict[str, str], scope: str,
             *, record: bool = True) -> None:
        for statement in nodes:
            if isinstance(statement, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                continue
            # Track aliases inside common control-flow blocks in execution
            # order. Branch disagreement remains unresolved, never exempted.
            if isinstance(statement, (ast.If, ast.For, ast.AsyncFor, ast.While,
                                      ast.With, ast.AsyncWith, ast.Try)):
                expressions: list[ast.expr] = []
                branches = [statement.body]
                if isinstance(statement, (ast.If, ast.While)):
                    expressions.append(statement.test)
                if isinstance(statement, (ast.For, ast.AsyncFor)):
                    expressions.append(statement.iter)
                if isinstance(statement, (ast.With, ast.AsyncWith)):
                    expressions.extend(item.context_expr for item in statement.items)
                if hasattr(statement, "orelse"):
                    branches.append(statement.orelse)
                if isinstance(statement, ast.Try):
                    branches.extend(handler.body for handler in statement.handlers)
                    branches.append(statement.finalbody)
                scan([ast.Expr(value=value) for value in expressions], env, scope, record=record)
                alternatives = [dict(env)]
                for body in branches:
                    branch_env = dict(env)
                    scan(body, branch_env, scope, record=record)
                    alternatives.append(branch_env)
                for name in set().union(*(alternative.keys() for alternative in alternatives)):
                    values = {alternative.get(name, "?") for alternative in alternatives}
                    env[name] = (next(iter(values)) if len(values) == 1 else
                                 "bound:?" if any(value.startswith("bound:") for value in values) else "?")
                continue
            # Calls are evaluated before the assignment that receives their result.
            if record:
                for node in ast.walk(statement):
                    if not isinstance(node, ast.Call):
                        continue
                    method = expr(node.func, env)
                    if method.startswith("bound:"):
                        receiver = method.removeprefix("bound:")
                        kind = ("proposal" if receiver == TARGET else
                                "other" if receiver in other_types else "unresolved")
                        found.append(ReservationCall(scope, node.lineno, receiver, kind))
            if isinstance(statement, ast.Assign):
                for target in statement.targets:
                    bind(target, statement.value, env)
            elif isinstance(statement, ast.AnnAssign):
                bind(statement.target, statement.value or statement.annotation, env)
            # Unsupported nested binding syntax stays conservatively unknown.
            for node in ast.walk(statement):
                if node is statement:
                    continue
                if isinstance(node, (ast.Assign, ast.AnnAssign)):
                    targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                    for target in targets:
                        bind(target, None, env)

    def arguments(function: ast.FunctionDef | ast.AsyncFunctionDef,
                  base: dict[str, str]) -> dict[str, str]:
        env = dict(base)
        for argument in (*function.args.posonlyargs, *function.args.args,
                         *function.args.kwonlyargs):
            env[argument.arg] = expr(argument.annotation, symbols)
        return env

    scan(tree.body, symbols, "<module>")
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            scan(node.body, arguments(node, symbols), node.name)
        elif isinstance(node, ast.ClassDef):
            fields: dict[str, str] = {}
            init = next((method for method in node.body
                         if isinstance(method, (ast.FunctionDef, ast.AsyncFunctionDef))
                         and method.name == "__init__"), None)
            if init is not None:
                env = arguments(init, symbols)
                scan(init.body, env, f"{node.name}.__init__", record=False)
                fields = {name: value for name, value in env.items()
                          if name.startswith("self.")}
            for method in node.body:
                if isinstance(method, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    scan(method.body, arguments(method, {**symbols, **fields}),
                         f"{node.name}.{method.name}")
    return found
