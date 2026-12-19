"""Birth phases and surviving assertion regressions for changed tests."""

from pathlib import Path
import re

from . import history, repo
from .quality_notes import annotations
from .rules import RULES
from .source import finding

RULE_NAMES = ('missing-why', 'missing-catches', 'launch-budget', 'loosened-assertion')
IMPLEMENTATION_PHASES = {'green', 'review-fix', 'bug-fix', 'hardening'}


class QualityHistory:
    def __init__(self, selection, budget):
        self.selection = selection
        self.budget = budget
        self.births = {}
        self.names = {}
        self.changes = []
        legacy = set()
        repository = selection.repository
        for order, (commit, _, _, phase, _, _) in enumerate(
                history.commits(repository, selection.ref, 'HEAD', first_parent=True)):
            parents = repo.git(repository, 'rev-list', '--parents', '-n', '1', commit).decode().split()[1:]
            before, after, moves = history.versions_in_commit(repository, commit, parents)
            for old, new in history.compare(before, after, moves):
                if old is not None and new is not None and old.test != new.test:
                    self.names = {name: new.test if current == old.test else current
                                  for name, current in self.names.items()}
                    self.names[old.test] = new.test
                if old is None and new.test not in legacy:
                    self.births.setdefault(new.test, (order, phase))
                elif old is not None and old.test not in self.births:
                    legacy.add(old.test)
                    if new is not None:
                        legacy.add(new.test)
                elif new is not None and old.test in self.births:
                    self.births[new.test] = self.births.pop(old.test)
                if (old is not None and old.path.suffix in {'.py', '.dart'}
                        and phase in IMPLEMENTATION_PHASES
                        and (new is None or old.source != new.source or old.disabled != new.disabled)):
                    self.changes.append((commit, old, new))
        self.current = {}
        self.pending = []
        self.skipped = []
        self.unsupported = set()
        from .ast_grep_languages import EXTENDED_LANGUAGES
        from .source import scan_paths

        paths = [repository / path for path in selection.changed.keys() | selection.untracked
                 if path.suffix in EXTENDED_LANGUAGES and path.suffix not in {'.py', '.dart', '.rs'}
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
        if relative.suffix not in {'.py', '.dart'}:
            if selected and str(path) not in self.unsupported:
                self.unsupported.add(str(path))
                self.skipped.extend(dict(rule=rule, path=str(path), reason='unsupported language')
                                    for rule in RULE_NAMES)
            return []
        lines = history.read_source(path).splitlines()
        rows = []
        for test in tests:
            identity = f'{relative}::{test.qualified}'
            why, catches = annotations(lines, test, comments, relative.suffix)
            text = '\n'.join(lines[test.start - 1:test.end])
            self.current[identity] = (path, test, text, lines)
            birth = self.births.get(identity)
            untracked = relative in self.selection.untracked
            if test not in selected or (birth is None and not untracked):
                continue
            if not any(why):
                rows.append(finding(path, test.line, 'missing-why', RULES['missing-why'].message))
            if untracked:
                self.skipped.extend(dict(rule=rule, path=str(path), reason='not committed')
                                    for rule in ('missing-catches', 'launch-budget'))
            elif birth[1] == 'red':
                if not any(catches):
                    rows.append(finding(path, test.line, 'missing-catches', RULES['missing-catches'].message))
                excluded = any(name in {'no-crash', 'source-reading'} and test.start <= line <= test.end
                               for line, name in issues)
                if not excluded:
                    self.pending.append((birth[0], str(relative), test.line, path, why))
        return rows

    def finish(self):
        from .assertion_strength import regression

        rows = []
        for _, _, line, path, why in sorted(self.pending)[self.budget:]:
            if not any(re.search(r'\bbudget\b', note, re.I) for note in why):
                rows.append(finding(path, line, 'launch-budget', RULES['launch-budget'].message))
        for commit, old, new in self.changes:
            identity = new.test if new else old.test
            current = self.current.get(self.names.get(identity, identity))
            if current is None and new is not None:
                continue
            current_text = current[2] if current else ''
            weakened, unknown, before, after = regression(old.text, current_text, old.path.suffix,
                                                               old_disabled=old.disabled,
                                                               new_disabled=current[1].disabled if current else False)
            if unknown:
                self.skipped.append(dict(rule='loosened-assertion', path=str(old.path), reason='unrecognized assertion'))
            if not weakened:
                continue
            causal, _, before, after = regression(old.text, new.text if new else '', old.path.suffix,
                                          old_disabled=old.disabled, new_disabled=new.disabled if new else False)
            if not causal:
                continue
            path, test = current[:2] if current else (old.path, None)
            line = test.line if test else old.line
            if current and after:
                line = next((index + 1 for index in range(test.start - 1, test.end)
                             if current[3][index].strip() in {item.strip() for item in after}), line)
            row = finding(path, line, 'loosened-assertion', RULES['loosened-assertion'].message)
            row.update(commit=commit, test=old.qualified, before=before, after=after)
            rows.append(row)
        return rows
