"""Static checks for the Python source shown in the editor."""

from __future__ import annotations

import ast
import io
import operator
import re
import symtable
import tokenize
import warnings
from dataclasses import dataclass


@dataclass(frozen=True)
class Diagnostic:
    severity: str
    code: str
    message: str
    line: int
    column: int
    suggestion: str = ""


@dataclass(frozen=True)
class _Sequence:
    kind: str
    length: int


_UNKNOWN = object()
_NUMERIC = (bool, int, float, complex)
_COMPARISONS = {
    ast.Lt: operator.lt, ast.LtE: operator.le, ast.Gt: operator.gt,
    ast.GtE: operator.ge, ast.Eq: operator.eq, ast.NotEq: operator.ne,
}
_SCOPES = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)
_COMPREHENSIONS = (ast.ListComp, ast.DictComp, ast.SetComp, ast.GeneratorExp)
_TERMINATORS = (ast.Return, ast.Raise, ast.Break, ast.Continue)
_DYNAMIC_SUITES = (ast.Try, ast.With, ast.AsyncWith, ast.Match)
if hasattr(ast, "TryStar"):
    _DYNAMIC_SUITES += (ast.TryStar,)
_LIST_MUTATORS = {"append", "extend", "insert", "pop", "remove", "clear", "reverse", "sort"}
_REFLECTIVE_NAMES = {"locals", "vars", "eval", "exec", "_getframe", "currentframe"}


def _literal(node):
    if isinstance(node, ast.Constant):
        return node.value
    if isinstance(node, ast.UnaryOp) and isinstance(node.operand, ast.Constant):
        operand = node.operand.value
        if type(operand) in _NUMERIC:
            if isinstance(node.op, ast.UAdd):
                return +operand
            if isinstance(node.op, ast.USub):
                return -operand
    return _UNKNOWN


def _integer(value):
    return int(value) if type(value) in (int, bool) else None


def _integer_text(value):
    if value.bit_length() <= 80:
        return str(value)
    return "a large negative integer" if value < 0 else "a large positive integer"


def _nested_scopes(table):
    yield table
    for child in table.get_children():
        yield from _nested_scopes(child)


def _child_references(table):
    for child in table.get_children():
        for symbol in child.get_symbols():
            if symbol.is_free() or symbol.is_nonlocal():
                yield symbol.get_name()
        if child.get_type() != "function":
            yield from _child_references(child)


def _scope_nodes(statements):
    for node in statements:
        yield node
        if isinstance(node, _SCOPES + _COMPREHENSIONS):
            continue
        if isinstance(node, ast.If) and (condition := _literal(node.test)) is not _UNKNOWN:
            yield from _scope_nodes(node.body if condition else node.orelse)
            continue
        for _, field in ast.iter_fields(node):
            if isinstance(field, list):
                yield from _scope_nodes(item for item in field if isinstance(item, ast.AST))
            elif isinstance(field, ast.AST):
                yield from _scope_nodes((field,))
        if isinstance(node, _TERMINATORS):
            break


class _Analyzer(ast.NodeVisitor):
    def __init__(self, source, tree, symbols):
        self.lines = source.replace("\r\n", "\n").replace("\r", "\n").split("\n")
        self.parentheses = None
        self.diagnostics = []
        self.known = {}
        self.assignments = None
        scopes = list(_nested_scopes(symbols))
        self.functions = {
            (table.get_name(), table.get_lineno()): table
            for table in scopes if table.get_type() == "function"
        }
        self.unshadowed = {"range", "print"}
        for table in scopes:
            for symbol in table.get_symbols():
                if symbol.is_assigned() or symbol.is_imported() or symbol.is_parameter():
                    self.unshadowed.discard(symbol.get_name())
        if any(
            isinstance(node, ast.ImportFrom) and node.names[0].name == "*"
            for node in ast.walk(tree)
        ):
            self.unshadowed.clear()

    def report(self, severity, code, message, node, suggestion=""):
        self.diagnostics.append(Diagnostic(
            severity, code, message, node.lineno, self.column(node.lineno, node.col_offset) + 1, suggestion,
        ))

    def column(self, line, byte_offset):
        # CPython AST columns count UTF-8 bytes, while the editor and tokenizer count characters.
        text = self.lines[line - 1]
        if text.isascii():
            return byte_offset
        return len(text.encode("utf-8")[:byte_offset].decode("utf-8", errors="ignore"))

    def value(self, node):
        if isinstance(node, ast.Name):
            return self.known.get(node.id, _UNKNOWN)
        if isinstance(node, (ast.List, ast.Tuple)):
            if all(not isinstance(item, ast.Starred) for item in node.elts):
                kind = "list" if isinstance(node, ast.List) else "tuple"
                return _Sequence(kind, len(node.elts))
        if isinstance(node, ast.Dict) and not node.keys:
            return _Sequence("dictionary", 0)
        return _literal(node)

    def block(self, statements, initial=None):
        outer = self.known
        self.known = {} if initial is None else initial.copy()
        previous = None
        for statement in statements:
            if isinstance(previous, _TERMINATORS):
                self.report(
                    "warning", "W003", "This statement and the rest of this block are unreachable.",
                    statement, "Review the unconditional exit immediately above this statement.",
                )
                break
            self.check_reassignment(previous, statement)
            self.visit(statement)
            previous = statement
        self.known = outer

    def generic_visit(self, node):
        # Suites in try, with, and match may start with different values.
        if isinstance(node, _DYNAMIC_SUITES):
            self.known.clear()
        for _, value in ast.iter_fields(node):
            if isinstance(value, list):
                if value and isinstance(value[0], ast.stmt):
                    self.block(value)
                else:
                    for child in value:
                        if isinstance(child, ast.AST):
                            self.visit(child)
            elif isinstance(value, ast.AST):
                self.visit(value)

    def visit_FunctionDef(self, node):
        for item in (*node.decorator_list, node.args, *getattr(node, "type_params", ())):
            self.visit(item)
        if node.returns:
            self.visit(node.returns)
        if node.decorator_list:
            self.known.clear()
        self.known.pop(node.name, None)
        outer = self.assignments
        self.assignments = {}
        self.block(node.body)
        table = self.functions.get((node.name, node.lineno))
        if table:
            self.check_unused_variables(table)
        self.assignments = outer

    visit_AsyncFunctionDef = visit_FunctionDef

    def visit_ClassDef(self, node):
        outer = self.assignments
        self.assignments = None
        self.generic_visit(node)
        self.assignments = outer
        self.known.clear()

    def visit_Lambda(self, node):
        self.visit(node.args)
        outer = self.known
        self.known = {}
        self.visit(node.body)
        self.known = outer

    def visit_ListComp(self, node):
        self.known.clear()
        self.generic_visit(node)
        self.known.clear()

    visit_SetComp = visit_DictComp = visit_GeneratorExp = visit_ListComp

    def check_unused_variables(self, table):
        if _REFLECTIVE_NAMES.intersection(table.get_identifiers()):
            return
        captured = set(_child_references(table))
        for name, target in self.assignments.items():
            if target is None or name.startswith("_") or name in captured:
                continue
            symbol = table.lookup(name)
            if symbol.is_local() and not (symbol.is_referenced() or symbol.is_parameter() or symbol.is_imported()):
                self.report(
                    "warning", "W001", f"Local variable '{name}' is assigned but never read.",
                    target, "Use the value, or remove the assignment if its right-hand side has no required effects.",
                )

    def visit_Name(self, node):
        if self.assignments is not None and isinstance(node.ctx, ast.Del):
            self.assignments[node.id] = None
        value = self.known.get(node.id)
        if not isinstance(node.ctx, ast.Load) or isinstance(value, _Sequence) and value.kind == "list":
            self.known.pop(node.id, None)

    def visit_Import(self, node):
        self.known.clear()

    visit_ImportFrom = visit_Import

    def visit_Await(self, node):
        self.generic_visit(node)
        self.known.clear()

    visit_Yield = visit_YieldFrom = visit_Await

    def visit_Attribute(self, node):
        self.visit(node.value)
        if not isinstance(node.ctx, ast.Load):
            self.known.clear()

    def visit_Assign(self, node):
        self.visit(node.value)
        value = self.value(node.value)
        if isinstance(value, _Sequence) and value.kind == "list" and len(node.targets) > 1:
            value = _UNKNOWN
        for target in node.targets:
            self.visit(target)
            self.record_assignment(target, node.value, value)

    def visit_AnnAssign(self, node):
        if node.value is not None:
            self.visit(node.value)
            value = self.value(node.value)
            self.visit(node.target)
            self.record_assignment(node.target, node.value, value)
        self.visit(node.annotation)

    def record_assignment(self, target, expression, value):
        if not isinstance(target, ast.Name):
            return
        if self.assignments is not None:
            self.assignments.setdefault(target.id, target)
        if value is not _UNKNOWN:
            self.known[target.id] = value
        if isinstance(expression, ast.BinOp) and isinstance(expression.op, ast.Add):
            words = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", target.id).lower().split("_")
            if {"avg", "average", "mean"}.intersection(words) and any(
                isinstance(term, ast.BinOp) and isinstance(term.op, ast.Div) and not self.parenthesized(term)
                for term in (expression.left, expression.right)
            ):
                self.report(
                    "info", "W007", "Division happens before addition in this average expression.",
                    expression, "If both terms belong in the numerator, put parentheses around their sum.",
                )

    def parenthesized(self, node):
        if self.parentheses is None:
            openings, closings = set(), set()
            previous = None
            tokens = tokenize.generate_tokens(io.StringIO("\n".join(self.lines)).readline)
            ignored = {tokenize.NEWLINE, tokenize.NL, tokenize.INDENT, tokenize.DEDENT, tokenize.COMMENT}
            for current in tokens:
                if current.type in ignored:
                    continue
                if previous is not None:
                    if previous.type == tokenize.OP and previous.string == "(":
                        openings.add(current.start)
                    if current.type == tokenize.OP and current.string == ")":
                        closings.add(previous.end)
                previous = current
            self.parentheses = openings, closings
        start = (node.lineno, self.column(node.lineno, node.col_offset))
        end = (node.end_lineno, self.column(node.end_lineno, node.end_col_offset))
        return start in self.parentheses[0] and end in self.parentheses[1]

    def check_reassignment(self, earlier, current):
        if not all(isinstance(item, ast.Assign) and len(item.targets) == 1 for item in (earlier, current)):
            return
        old, new = earlier.targets[0], current.targets[0]
        if not isinstance(old, ast.Name) or not isinstance(new, ast.Name) or old.id != new.id:
            return
        if _literal(earlier.value) is _UNKNOWN or _literal(current.value) is _UNKNOWN:
            return
        self.report(
            "warning", "W002", f"'{new.id}' is reassigned before its preceding value is read.",
            new, "Review whether the first assignment is needed.",
        )

    def visit_BinOp(self, node):
        self.visit(node.left)
        left = self.value(node.left)
        self.visit(node.right)
        self.check_division(node.op, left, node.right)

    def visit_AugAssign(self, node):
        left = self.value(node.target)
        if not isinstance(node.target, ast.Name):
            self.visit(node.target)
        self.visit(node.value)
        self.check_division(node.op, left, node.value)
        if isinstance(node.target, ast.Name):
            self.visit(node.target)

    def visit_NamedExpr(self, node):
        self.visit(node.value)
        self.visit(node.target)

    def check_division(self, op, left, divisor):
        right = self.value(divisor)
        division = isinstance(op, (ast.Div, ast.FloorDiv))
        numeric_modulo = isinstance(op, ast.Mod) and type(left) in _NUMERIC
        if (division or numeric_modulo) and type(right) in _NUMERIC and right == 0:
            self.report(
                "error", "E002", "The divisor is zero.", divisor,
                "Use a nonzero divisor or handle the zero case before the operation.",
            )

    def visit_Subscript(self, node):
        if not isinstance(node.value, ast.Name):
            self.visit(node.value)
        self.visit(node.slice)
        value = self.value(node.value)
        index = _integer(self.value(node.slice))
        sequence = value if isinstance(value, _Sequence) else None
        if isinstance(value, (str, bytes)):
            sequence = _Sequence(type(value).__name__, len(value))
        if sequence is not None and sequence.kind != "dictionary" and index is not None:
            if not -sequence.length <= index < sequence.length:
                self.report(
                    "error", "E003", f"Index {_integer_text(index)} is outside this {sequence.kind} of length {sequence.length}.",
                    node.slice, "Check the index against the sequence length before accessing it.",
                )
        if isinstance(node.value, ast.Name) and (
            isinstance(node.ctx, ast.Del) or isinstance(node.ctx, ast.Store) and isinstance(node.slice, ast.Slice)
        ):
            self.known.pop(node.value.id, None)

    def range_arguments(self, node):
        if not (
            "range" in self.unshadowed and isinstance(node, ast.Call) and
            isinstance(node.func, ast.Name) and node.func.id == "range" and
            not node.keywords and 1 <= len(node.args) <= 3
        ):
            return None
        values = [_integer(self.value(argument)) for argument in node.args]
        if any(value is None for value in values):
            return None
        if len(values) == 1:
            return 0, values[0], 1
        if len(values) == 2:
            return values[0], values[1], 1
        return tuple(values)

    def visit_Call(self, node):
        self.generic_visit(node)
        arguments = self.range_arguments(node)
        if arguments and arguments[2] == 0:
            self.report("error", "E004", "The step in range() is zero.", node.args[2], "Use a nonzero step.")
        self.known.clear()

    def visit_Dict(self, node):
        seen = set()
        for key, value in zip(node.keys, node.values):
            if key is not None:
                self.visit(key)
                literal = _literal(key)
                if literal is not _UNKNOWN:
                    if literal in seen:
                        self.report(
                            "warning", "W008", "This dictionary key overwrites an earlier entry.", key,
                            "Use distinct keys or remove the earlier entry if the overwrite is intentional.",
                        )
                    seen.add(literal)
            self.visit(value)

    def visit_If(self, node):
        self.visit(node.test)
        condition = _literal(node.test)
        if condition is _UNKNOWN:
            self.block(node.body, self.known)
            self.block(node.orelse, self.known)
        else:
            live, dead = (node.body, node.orelse) if condition else (node.orelse, node.body)
            if dead:
                self.report(
                    "warning", "W003", "This branch cannot run with this condition.", dead[0],
                    "Review the condition and the statements in this branch.",
                )
            self.block(live, self.known)
        self.known.clear()

    def visit_For(self, node):
        value = self.value(node.iter)
        arguments = self.range_arguments(node.iter)
        empty = isinstance(value, _Sequence) and value.length == 0 or isinstance(value, (str, bytes)) and not value
        if arguments:
            start, stop, step = arguments
            empty = step > 0 and start >= stop or step < 0 and start <= stop
        self.visit(node.iter)
        if empty:
            self.report(
                "warning", "W004", "This loop iterates over an empty sequence.", node.iter,
                "Review the iterable or the start, stop, and step values.",
            )
        elif isinstance(value, _Sequence) and value.kind == "list" and isinstance(node.iter, ast.Name):
            self.check_list_mutation(node, node.iter.id)
        if not arguments or arguments[2] != 0:
            if not empty:
                self.visit(node.target)
                self.block(node.body)
            self.block(node.orelse)
        self.known.clear()

    def visit_AsyncFor(self, node):
        self.visit(node.iter)
        self.visit(node.target)
        self.block(node.body)
        self.block(node.orelse)
        self.known.clear()

    def check_list_mutation(self, loop, name):
        mutations = []
        augmented = set()
        for node in _scope_nodes([loop.target, *loop.body]):
            if isinstance(node, ast.AugAssign) and isinstance(node.target, ast.Name) and node.target.id == name:
                if not isinstance(node.op, (ast.Add, ast.Mult)):
                    return
                augmented.add(node.target)
                mutations.append(node)
            if isinstance(node, ast.Name) and node.id == name and not isinstance(node.ctx, ast.Load) and node not in augmented:
                return
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.ExceptHandler)):
                if node.name == name:
                    return
            if isinstance(node, ast.alias) and (node.asname or node.name.split(".")[0]) == name:
                return
            if isinstance(node, (ast.MatchAs, ast.MatchStar)) and node.name == name:
                return
            if isinstance(node, ast.MatchMapping) and node.rest == name:
                return
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                owner = node.func.value
                if isinstance(owner, ast.Name) and owner.id == name and node.func.attr in _LIST_MUTATORS:
                    mutations.append(node)
            if isinstance(node, ast.Subscript) and isinstance(node.value, ast.Name) and node.value.id == name:
                if isinstance(node.ctx, ast.Del) or isinstance(node.ctx, ast.Store) and isinstance(node.slice, ast.Slice):
                    mutations.append(node)
        for node in mutations:
            self.report(
                "warning", "W006", f"Changing '{name}' here can affect this loop's iteration.", node,
                "Iterate over a copy or collect changes to apply after the loop.",
            )

    def visit_While(self, node):
        condition = self.while_condition(node.test)
        stalled = condition is True and self.stalled_loop(node)
        if condition is False:
            self.report(
                "warning", "W004", "This while condition is false before the first iteration.",
                node.test, "Review the initial values and the condition.",
            )
        elif stalled:
            self.report(
                "warning", "W005", "The updates in this loop do not make its condition false.",
                node.test, "Check the counter update and add a reachable exit if the loop should terminate.",
            )
        self.visit(node.test)
        if condition is not False:
            self.block(node.body)
        if not stalled:
            self.block(node.orelse)
        self.known.clear()

    def comparison(self, test):
        if isinstance(test, ast.Name) and _integer(self.value(test)) is not None:
            return test, ast.Constant(0), ast.NotEq
        if isinstance(test, ast.UnaryOp) and isinstance(test.op, ast.Not):
            operand = test.operand
            if _integer(self.value(operand)) is not None:
                return operand, ast.Constant(0), ast.Eq
        if not isinstance(test, ast.Compare) or len(test.ops) != 1:
            return None
        left, right = test.left, test.comparators[0]
        op = type(test.ops[0])
        if op not in _COMPARISONS or not all(isinstance(item, (ast.Name, ast.Constant, ast.UnaryOp)) for item in (left, right)):
            return None
        if any(_integer(self.value(item)) is None for item in (left, right)):
            return None
        return left, right, op

    def while_condition(self, test):
        comparison = self.comparison(test)
        if comparison:
            left, right, op = comparison
            return _COMPARISONS[op](self.value(left), self.value(right))
        value = self.value(test)
        if isinstance(value, _Sequence):
            return bool(value.length)
        return None if value is _UNKNOWN else bool(value)

    def stalled_loop(self, loop):
        comparison = self.comparison(loop.test)
        if comparison is None and not isinstance(loop.test, ast.Constant):
            return False
        names = {part.id for part in comparison[:2] if isinstance(part, ast.Name)} if comparison else set()
        integer_names = {name for name, value in self.known.items() if _integer(value) is not None}
        changes = {}
        for statement in loop.body:
            if isinstance(statement, ast.Pass):
                continue
            if isinstance(statement, ast.Expr) and (
                _literal(statement.value) is not _UNKNOWN or self.simple_print(statement.value)
            ):
                continue
            update = self.counter_update(statement)
            if update is None:
                return False
            name, delta, reset = update
            if reset is not None:
                integer_names.add(name)
            elif name not in integer_names:
                return False
            if name in names:
                if name in changes:
                    return False
                changes[name] = (delta, reset)
        if not changes:
            return True
        if len(changes) != 1:
            return False
        left, right, op = comparison
        name, (delta, reset) = next(iter(changes.items()))
        left_value, right_value = self.value(left), self.value(right)
        left_updated = isinstance(left, ast.Name) and left.id == name
        right_updated = isinstance(right, ast.Name) and right.id == name
        if left_updated and right_updated:
            return True
        if reset is not None:
            return _COMPARISONS[op](reset if left_updated else left_value, reset if right_updated else right_value)
        difference = left_value - right_value
        shift = delta if left_updated else -delta
        if op in (ast.Lt, ast.LtE):
            return shift <= 0
        if op in (ast.Gt, ast.GtE):
            return shift >= 0
        if op is ast.Eq:
            return shift == 0
        return shift == 0 or difference * shift > 0 or (-difference) % shift != 0

    def simple_print(self, node):
        return (
            "print" in self.unshadowed and isinstance(node, ast.Call) and
            isinstance(node.func, ast.Name) and node.func.id == "print" and not node.keywords and
            all(
                _literal(arg) is not _UNKNOWN or isinstance(arg, ast.Name) and
                type(self.value(arg)) in (type(None), bool, int, float, complex, str, bytes)
                for arg in node.args
            )
        )

    @staticmethod
    def counter_update(statement):
        if isinstance(statement, ast.AugAssign) and isinstance(statement.target, ast.Name):
            delta = _integer(_literal(statement.value))
            if delta is not None and isinstance(statement.op, (ast.Add, ast.Sub)):
                return statement.target.id, delta if isinstance(statement.op, ast.Add) else -delta, None
        if not isinstance(statement, ast.Assign) or len(statement.targets) != 1:
            return None
        target, value = statement.targets[0], statement.value
        if not isinstance(target, ast.Name):
            return None
        reset = _integer(_literal(value))
        if reset is not None:
            return target.id, 0, reset
        if isinstance(value, ast.BinOp) and isinstance(value.op, (ast.Add, ast.Sub)):
            left, right = value.left, value.right
            if isinstance(value.op, ast.Add) and isinstance(right, ast.Name) and right.id == target.id:
                left, right = right, left
            delta = _integer(_literal(right))
            if isinstance(left, ast.Name) and left.id == target.id and delta is not None:
                return target.id, delta if isinstance(value.op, ast.Add) else -delta, None
        return None


def analyze(source: str, filename: str = "<editor>") -> list[Diagnostic]:
    """Analyze valid Python by source location and return a parser diagnostic for invalid Python."""
    tree = None
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", SyntaxWarning)
            tree = ast.parse(source, filename=filename)
            # Parsing alone accepts constructs such as a module-level return.
            compile(tree, filename, "exec", dont_inherit=True)
            symbols = symtable.symtable(source, filename, "exec")
        analyzer = _Analyzer(source, tree, symbols)
        analyzer.block(tree.body)
    except SyntaxError as error:
        line = max(error.lineno or 1, 1)
        column = max(error.offset or 1, 1)
        if tree is not None and error.text is None:
            # Semantic errors from the compiler may still carry an AST byte offset.
            lines = source.replace("\r\n", "\n").replace("\r", "\n").split("\n")
            if line <= len(lines) and not lines[line - 1].isascii():
                prefix = lines[line - 1].encode("utf-8")[:column - 1]
                column = len(prefix.decode("utf-8", errors="ignore")) + 1
        return [Diagnostic(
            "error", "E001", error.msg, line, column,
            "Review the syntax or indentation at this location.",
        )]
    except (RecursionError, UnicodeEncodeError) as error:
        message = "This source is too deeply nested to analyze." if isinstance(error, RecursionError) else "The source contains invalid Unicode."
        return [Diagnostic("error", "E001", message, 1, 1)]
    return sorted(analyzer.diagnostics, key=lambda item: (item.line, item.column, item.code))
