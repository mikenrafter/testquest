"""Birth phases and launch budgets for changed tests."""

from pathlib import Path

from . import history, repo
from .ast_grep_languages import ECMASCRIPT_LANGUAGES
from .quality_notes import annotations, notes_by_test, words
from .rules import RULES
from .source import finding

QUALITY_SUFFIXES = frozenset({'.py', '.dart', '.rs', '.kt', '.kts', '.java', *ECMASCRIPT_LANGUAGES})

RULE_NAMES = ('missing-why', 'missing-catches', 'launch-budget')


class QualityHistory:
    def __init__(self, selection, budget):
        self.selection = selection
        self.budget = budget
        self.births = {}
        legacy = set()
        repository = selection.repository
        for order, (commit, _, _, phase, _, _) in enumerate(
                history.commits(repository, selection.ref, 'HEAD', first_parent=True)):
            parents = repo.git(repository, 'rev-list', '--parents', '-n', '1', commit).decode().split()[1:]
            errors = []
            replacements = set()
            before, after, moves = history.versions_in_commit(repository, commit, parents, suffixes=QUALITY_SUFFIXES,
                                                               require_parse=False, parse_errors=errors, supported_replacements=replacements)
            selection.unreadable.difference_update(replacements)
            selection.supported_replacements.update(replacements)
            legacy = {identity for identity in legacy if Path(identity.split("::", 1)[0]) not in replacements}
            selection.unreadable.update(Path(row['path']) for row in errors
                                        if Path(row['path']).suffix in {'.kt', '.kts', '.java'})
            selection.unreadable.update(new for old, new in moves.items() if old in selection.unreadable)
            selection.supported_replacements.update(new for old, new in moves.items()
                                                     if old in selection.supported_replacements)
            for old, new in moves.items():
                if new not in selection.unreadable:
                    continue
                legacy.update(f"{new}::{identity.split('::', 1)[1]}"
                              for identity in tuple(legacy) if identity.startswith(f"{old}::"))
            comparisons = list(history.compare(before, after, moves))
            previous_births = self.births.copy()
            for old, new in comparisons:
                if (old is not None and new is not None and old.test != new.test
                        and Path(new.test.split("::", 1)[0]).suffix in {".kt", ".kts", ".java"}):
                    self.births.pop(old.test, None)
                    legacy.discard(old.test)
            for old, new in comparisons:
                version = new if new is not None else old
                if Path(version.test.split("::", 1)[0]).suffix not in {".kt", ".kts", ".java"}:
                    if old is None:
                        if new.test not in legacy:
                            self.births.setdefault(new.test, (order, phase))
                    elif old.test not in self.births:
                        legacy.add(old.test)
                        if new is not None:
                            legacy.add(new.test)
                    elif new is not None:
                        self.births[new.test] = self.births.pop(old.test)
                    continue
                if old is None:
                    if new.test not in legacy:
                        self.births.setdefault(new.test, (order, phase))
                    continue
                elif old.test not in previous_births:
                    legacy.add(new.test if new is not None else old.test)
                elif new is not None:
                    self.births[new.test] = previous_births[old.test]
        self.legacy = legacy
        self.pending = []
        self.skipped = []
        self.unsupported = set()
        from .ast_grep_languages import EXTENDED_LANGUAGES
        from .source import scan_paths

        paths = [repository / path for path in selection.changed.keys() | selection.untracked
                 if path.suffix in EXTENDED_LANGUAGES and path.suffix not in QUALITY_SUFFIXES
                 and (repository / path).is_file()]
        if paths:
            from .ast_grep_lint import parse
        for path, tests, _ in scan_paths(paths, [], inventory=True, parser=parse if paths else None):
            if selection(path, tests):
                self.unsupported.add(str(path.relative_to(repository)))
                self.skipped.extend(dict(rule=rule, path=str(path.relative_to(repository)),
                                         reason='unsupported language') for rule in RULE_NAMES)


    def scan(self, path, tests, comments, issues):
        relative = Path(path.resolve().relative_to(self.selection.repository.resolve()))
        selected = self.selection(path, tests)
        if relative.suffix not in QUALITY_SUFFIXES:
            if selected and str(path) not in self.unsupported:
                self.unsupported.add(str(path))
                self.skipped.extend(dict(rule=rule, path=str(path), reason='unsupported language')
                                    for rule in RULE_NAMES)
            return []
        uncertain = relative in self.selection.unreadable
        if selected and uncertain and not any(row['path'] == str(path) for row in self.skipped):
            self.skipped.extend(dict(rule=rule, path=str(path), reason='unreadable JVM history; birth and span evidence is inconclusive')
                                for rule in RULE_NAMES)
        lines = history.read_source(path).splitlines()
        rows = []
        for test, notes in notes_by_test(path, lines, tests, comments):
            identity = f'{relative}::{test.qualified}'
            why, catches = annotations(notes)
            birth = self.births.get(identity)
            if birth is None and relative in self.selection.supported_replacements:
                birth = (0, "red")
            untracked = relative in self.selection.untracked
            if test not in selected or (birth is None and not untracked and not uncertain):
                continue
            if uncertain and identity in self.legacy:
                continue
            if not any(why):
                rows.append(finding(path, test.line, 'missing-why', RULES['missing-why'].message))
            if uncertain:
                continue
            if untracked:
                self.skipped.extend(dict(rule=rule, path=str(path), reason='not committed')
                                    for rule in ('missing-catches', 'launch-budget'))
            elif birth[1] == 'red':
                if not any(catches):
                    rows.append(finding(path, test.line, 'missing-catches', RULES['missing-catches'].message))
                excluded = any(name in {'no-crash', 'source-reading'} and test.start <= line <= test.end
                               for line, name in issues)
                if not excluded:
                    self.pending.append((birth[0], str(relative), test.line, path, why, test))
        return rows

    def finish(self):
        rows = []
        for _, _, line, path, why, test in sorted(self.pending, key=lambda item: item[:3])[self.budget:]:
            if not any('budget' in words(note) for note in why):
                rows.append((finding(path, line, 'launch-budget', RULES['launch-budget'].message), test))
        return rows
