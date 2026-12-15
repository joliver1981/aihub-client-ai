"""Set Variable formulas: placeholders, dates, and what happens when one fails.

Used by WorkflowExecutionEngine._execute_set_variable_node. The engine builds
the names a formula can use and evaluates it; this module does the parts that
went wrong silently until 2026-12-15:

* `${name}` outside quotes is the variable itself (`${a} + ${b}`), as before.
  Inside quotes it is now the variable's VALUE as text ('${name}.txt'). It used
  to become the variable's NAME, with no warning.
* A formula that cannot be calculated fails the step, so the run follows the
  step's fail connection or stops, and says which values it had. It used to log
  a warning and hand the formula's own text to the next step as the value.
  Plain text typed into a field marked as an expression ("Hello ${name}", a
  file path, "terms and conditions") is still used as text.
* `datetime` works in the three ways people and models write it.

WORKFLOW_STRICT_FORMULAS=false brings back "use the text" for failed formulas.
"""
from __future__ import annotations

import ast
import datetime
import importlib
import os
import re
from typing import Callable, Dict, List, Tuple

_OFF = ("false", "0", "no", "off")
_PLACEHOLDER = re.compile(r"\$\{([^}]+)\}")
_STRING_START = re.compile(r"(?i)(?:[rbuf]|rb|br|rf|fr)?('''|\"\"\"|'|\")")
_OPEN, _CLOSE = "", ""          # private-use characters: cannot clash with real text
_MARK = re.compile(f"{_OPEN}(\\d+){_CLOSE}")


def strict_formulas() -> bool:
    return str(os.getenv("WORKFLOW_STRICT_FORMULAS", "true")).strip().lower() not in _OFF


# ---------------------------------------------------------------- placeholders

def _mark_quoted(expression: str, resolve: Callable[[str], str]) -> Tuple[str, List[str], List[str]]:
    """Turn `${x}` into `x` outside quotes, and into a marker inside them.

    Returns (python source, values for the markers, references not found).
    Follows string prefixes, escapes, triple quotes and the {fields} of an
    f-string, where `${x}` is code again and stays the variable itself."""
    out: List[str] = []
    values: List[str] = []
    missing: List[str] = []
    stack: List[dict] = []          # open strings and f-string fields, innermost last
    i, n = 0, len(expression)
    while i < n:
        top = stack[-1] if stack else None
        in_string = bool(top) and top["kind"] == "string"
        ph = _PLACEHOLDER.match(expression, i)
        if ph:
            if not in_string:
                out.append(ph.group(1))
            else:
                text = resolve(ph.group(0))
                if text == ph.group(0):                       # not a variable
                    if not top["f"]:
                        missing.append(ph.group(0))
                        values.append(ph.group(0))
                        out.append(f"{_OPEN}{len(values) - 1}{_CLOSE}")
                        i = ph.end()
                        continue
                    out.append("$")                           # f"${total:,.2f}" = a dollar sign and a field
                    i += 1
                    continue
                values.append(text)
                out.append(f"{_OPEN}{len(values) - 1}{_CLOSE}")
            i = ph.end()
            continue
        ch = expression[i]
        if in_string:
            if ch == "\\" and i + 1 < n:
                out.append(expression[i:i + 2]); i += 2
                continue
            if expression.startswith(top["quote"], i):
                out.append(top["quote"]); i += len(top["quote"]); stack.pop()
                continue
            if top["f"] and ch in "{}":
                if expression.startswith(ch * 2, i):
                    out.append(ch * 2); i += 2
                    continue
                if ch == "{":
                    stack.append({"kind": "field", "depth": 0})
            out.append(ch); i += 1
            continue
        start = _STRING_START.match(expression, i)
        if start and not (i and (expression[i - 1].isalnum() or expression[i - 1] == "_")):
            prefix = expression[i:start.start(1)].lower()
            stack.append({"kind": "string", "quote": start.group(1), "f": "f" in prefix})
            out.append(start.group(0)); i = start.end()
            continue
        if top:                                               # inside an f-string field
            if ch == "{":
                top["depth"] += 1
            elif ch == "}":
                if top["depth"] == 0:
                    stack.pop()
                else:
                    top["depth"] -= 1
        out.append(ch); i += 1
    return "".join(out), values, missing


class _FillMarkers(ast.NodeTransformer):
    def __init__(self, values: List[str]):
        self.values = values

    def visit_Constant(self, node: ast.Constant):
        if isinstance(node.value, str) and _OPEN in node.value:
            text = _MARK.sub(lambda m: self.values[int(m.group(1))], node.value)
            return ast.copy_location(ast.Constant(value=text), node)
        return node


def compile_formula(expression: str, resolve: Callable[[str], str]):
    """-> (code object, python source for the log, references not found).

    `resolve` gets "${name}" and returns its value as text, or the same
    "${name}" when there is no such variable. Values are placed in the parsed
    formula, never pasted into its source, so quotes, backslashes or braces in
    a value cannot change the formula. Raises SyntaxError for non-Python."""
    source, values, missing = _mark_quoted(expression, resolve)
    tree = ast.parse(source.strip(), mode="eval")
    if values:
        tree = ast.fix_missing_locations(_FillMarkers(values).visit(tree))
    shown = _MARK.sub(lambda m: values[int(m.group(1))], source)
    return compile(tree, "<formula>", "eval"), shown, missing


# ----------------------------------------------------------------------- dates

class _FormulaDatetime:
    """`datetime` in a formula. The module and its main class share the name and
    authors use both: datetime.now() and datetime.datetime.now() both work."""

    def __getattr__(self, name):
        if name.startswith("_"):
            raise AttributeError(name)
        return getattr(datetime, name) if hasattr(datetime, name) else getattr(datetime.datetime, name)

    def __call__(self, *args, **kwargs):
        return datetime.datetime(*args, **kwargs)


FORMULA_DATETIME = _FormulaDatetime()
_IMPORTABLE = ("datetime", "zoneinfo", "math", "json", "re")
_NEEDED_BY_DATETIME = ("time", "_strptime")     # Python itself imports these for strftime() and strptime()


def formula_import(name, globals=None, locals=None, fromlist=(), level=0):
    """__import__ inside a formula: only the harmless modules formulas use."""
    if name not in _IMPORTABLE + _NEEDED_BY_DATETIME or level:
        raise ImportError(f"'{name}' is not available in a formula "
                          f"(available: {', '.join(_IMPORTABLE)})")
    return importlib.import_module(name)


def storable(value):
    """A workflow variable is saved as JSON, which has no dates: keep them as text."""
    if isinstance(value, (datetime.datetime, datetime.date, datetime.time)):
        return value.isoformat()
    if isinstance(value, datetime.timedelta):
        return str(value)
    return value


# ------------------------------------------------------------ a formula failed

_SIGNALS = (ast.Subscript, ast.Lambda, ast.JoinedStr,
            ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)


def _is_formula(expression: str, marked: bool, looks_like_python: bool, names: Dict, exc: Exception) -> bool:
    """Was this meant as a formula, or is it plain text in a field marked as one?"""
    try:
        source, _, _ = _mark_quoted(expression, lambda ref: "")
        tree = ast.parse(source.strip(), mode="eval")
    except (SyntaxError, ValueError):
        # Not Python at all. A sentence that merely contains "max (" is text;
        # broken Python in a field marked as an expression is a broken formula.
        return marked and looks_like_python
    nodes = list(ast.walk(tree))
    calls = [x for x in nodes if isinstance(x, ast.Call)]
    if any(isinstance(x, _SIGNALS) for x in nodes) \
            or any(isinstance(x, ast.Constant) and isinstance(x.value, str) for x in nodes) \
            or any(isinstance(c.func, ast.Attribute) for c in calls):
        return True
    used = {x.id for x in nodes if isinstance(x, ast.Name)}
    known = used & set(names)
    if calls:
        return bool(known)                                    # "Total (USD)" knows none of its names
    if isinstance(exc, NameError):
        return False                                          # "active", "terms and conditions"
    return any(isinstance(x, (ast.List, ast.Dict, ast.Set)) for x in nodes)


def failure_message(expression: str, exc: Exception, marked: bool, looks_like_python: bool,
                    names: Dict, builtin_names) -> str | None:
    """The error for a formula that failed, or None when it is text to be used as it is."""
    if not strict_formulas() or not _is_formula(expression, marked, looks_like_python, names, exc):
        return None
    shown = expression if len(expression) <= 200 else expression[:200] + "…"
    msg = f"The formula could not be calculated: {type(exc).__name__}: {str(exc)[:160]}. Formula: {shown}"
    try:
        tree = ast.parse(_mark_quoted(expression, lambda ref: "")[0].strip(), mode="eval")
        used = []
        for x in ast.walk(tree):
            if isinstance(x, ast.Name) and x.id in names and x.id not in builtin_names and x.id not in used:
                used.append(x.id)
        if used:
            values = []
            for name in used[:4]:
                r = repr(names[name])
                values.append(f"{name} = {r if len(r) <= 60 else r[:60] + '…'}")
            msg += ". Values it had: " + "; ".join(values)
    except (SyntaxError, ValueError):
        pass
    return msg
