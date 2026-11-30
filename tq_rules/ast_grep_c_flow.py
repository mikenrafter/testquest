"""Track which C checks run on every modeled path to each kind of exit."""

from .ast_grep import children, offset
from .ast_grep_c_checks import observations, spelling, truth


CHECKED = None  # Distinguishes “some check” from any particular positive detector.
NEXT = {"next": frozenset()}


def join(*branches):
    result = {}
    for branch in branches:
        for exit_kind, facts in branch.items():
            result[exit_kind] = result.get(exit_kind, facts) & facts
    return result


def then(first, second):
    if "next" not in first:
        return first
    facts = first["next"]
    return join({kind: state for kind, state in first.items() if kind != "next"},
                {kind: facts | state for kind, state in second.items()})


def consume(flow, *kinds):
    return join(*({"next" if k in kinds else k: facts} for k, facts in flow.items()))


class Flow:
    def __init__(self, checks):
        self.checks = checks

    def sequence(self, nodes):
        result = NEXT
        for node in nodes:
            if "next" not in result:
                break
            result = then(result, self.visit(node))
        return result

    def branch(self, condition, yes, no=None):
        value = truth(condition)
        branches = []
        if value is not False:
            branches.append(self.visit(yes))
        if value is not True:
            branches.append(self.visit(no))
        return then(self.visit(condition), join(*branches))

    def loop(self, node):
        kind = node.kind()
        condition = node.field("condition")
        value = truth(condition) if condition is not None else True
        body = node.field("body")
        if kind == "do_statement":
            once = then(consume(self.visit(body), "continue"), self.visit(condition))
            return consume(once, "break")
        start = then(self.visit(node.field("initializer")), self.visit(condition))
        # A first trip is all we need to prove a guaranteed check. Assume
        # completion after it rather than trying to prove termination.
        trips = []
        if value is not True:
            trips.append(NEXT)
        if value is not False:
            first = then(consume(self.visit(body), "continue"), self.visit(node.field("update")))
            trips.append(consume(first, "break"))
        return then(start, join(*trips))

    def visit(self, node):
        if node is None:
            return NEXT
        kind = node.kind()
        if kind == "call_expression" and offset(node) in self.checks:
            predicate = self.checks[offset(node)]
            return {"next": frozenset([CHECKED, *(key for key, present in observations(predicate) if present)])}
        if kind in {"if_statement", "conditional_expression"}:
            return self.branch(node.field("condition"), node.field("consequence"), node.field("alternative"))
        if kind == "binary_expression":
            op = spelling(node.field("operator"))
            if op in {"&&", "||"}:
                right = node.field("right")
                return self.branch(node.field("left"), right if op == "&&" else None,
                                   right if op == "||" else None)
        if kind in {"do_statement", "while_statement", "for_statement"}:
            return self.loop(node)
        if kind in {"return_statement", "break_statement", "continue_statement", "goto_statement"}:
            return then(self.sequence(children(node)), {kind.removesuffix("_statement"): frozenset()})
        if kind in {"sizeof_expression", "alignof_expression", "generic_expression",
                    "function_definition", "preproc_def", "preproc_function_def"}:
            return NEXT
        if kind in {"preproc_if", "preproc_ifdef", "preproc_elif", "preproc_elifdef", "preproc_else"}:
            alternatives = node.field("alternative")
            condition = node.field("condition") or node.field("name")
            live = self.sequence(child for child in children(node) if child not in (condition, alternatives))
            return join(NEXT, live, self.visit(alternatives))
        if kind == "switch_statement":
            # Cases may be entered directly. Don't infer a guaranteed check
            # from their order, but keep returns and other early exits.
            body = node.field("body")
            cases = [] if body is None else [child for child in children(body)
                                             if child.kind() == "case_statement"]
            paths = join(NEXT, *(self.visit(case) for case in cases))
            return then(self.visit(node.field("condition")), consume(paths, "break"))
        return self.sequence(children(node))

    def guaranteed(self, body):
        exits = self.visit(body)
        return frozenset.intersection(*exits.values()) if exits else frozenset()
