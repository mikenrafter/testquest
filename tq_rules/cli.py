import argparse
from pathlib import Path
import json
import subprocess
import sys

from . import catches, history, ledger, ledger_config, ledger_report, lint, props, repo, rules, witness
from . import slice_commands


def print_findings(rows, as_json, *, suppressed=None, no_crash=0, skipped=None):
    if as_json:
        output = rows if suppressed is None else {"findings": rows, "suppressed": suppressed}
        if skipped:
            output["skipped"] = skipped
        if no_crash:
            output["summary"] = {"no_crash": no_crash}
        print(json.dumps(output, indent=2))
    else:
        for row in rows:
            detail = f" [row {row['row']}]" if "row" in row else ""
            print("{path}:{line} {rule} {message}".format(**row) + detail)
            if row.get("level") != "advisory" and "fix" in row:
                print(f"  fix: {row['fix']}")
        if suppressed:
            count = len(suppressed)
            noun = "finding" if count == 1 else "findings"
            print(f"Suppressed {count} {noun}.")
        if no_crash:
            noun = "test" if no_crash == 1 else "tests"
            print(f"{no_crash} new no-crash {noun}: confirm each belongs")
        unsupported = set()
        for row in skipped or []:
            if row['reason'] == 'unsupported language':
                unsupported.add(row['path'])
            else:
                print("inconclusive: {rule} {path}: {reason}".format(**row))
        if unsupported:
            noun = "file" if len(unsupported) == 1 else "files"
            print(f"inconclusive: {len(unsupported)} test {noun}: unsupported language")
    if any(row.get("level") != "advisory" for row in rows):
        return 1
    return 3 if any(row['reason'] != 'unsupported language' for row in skipped or []) else 0


def main():
    parser = argparse.ArgumentParser(description="Check how tests observe failures.")
    commands = parser.add_subparsers(dest="command", required=True)
    for name, help_text in (("lint", "Find weak assertions and fixtures."),
                            ("witness", "Find conditional checks without reachability evidence.")):
        scan = commands.add_parser(name, help=help_text)
        scan.add_argument("paths", nargs="*" if name == "lint" else "+")
        if name == "lint":
            scan.add_argument("--since")
            scan.add_argument("--launch-budget", type=int, default=12)
        scan.add_argument("--engine", choices=("legacy", "ast-grep"), default="legacy")
        scan.add_argument("--json", action="store_true")
    ledger.add_commands(commands.add_parser("log", help="Record and report test evidence."))
    catalogue = commands.add_parser("rules", help="Show finding rules and rework recipes.")
    catalogue.add_argument("rule", nargs="?", choices=sorted(rules.RULES))
    catalogue.add_argument("--lang", choices=rules.LANGUAGES)
    replay = commands.add_parser("catches", help="Replay named faults in a temporary copy.")
    replay.add_argument("--repo", default=".")
    replay.add_argument("--worktree", action="store_true")
    replay.add_argument("--cmd",
                        help="Test command with optional {test} placeholder (default: Python unittest).")
    replay.add_argument("--build-cmd",
                        help="Build command for C or Java, run before --cmd in each copy. Accepts {test}.")
    replay.add_argument("--candidate-budget", type=int, default=4,
                        help="Maximum derived source candidates per named test (default: 4).")
    replay.add_argument("--fault-sets", choices=("single", "pairs", "all", "source"), default="single",
                        help="JVM faults alone (default), plus same-file pairs or all together, "
                             "or source replay with a separate build per edit.")
    replay.add_argument("--compile-task", help="Explicit Gradle compile task for a custom unit-test task.")
    replay.add_argument("--experimental-handoff-credit", action="store_true",
                        help="Label a crash that a traced task handoff links to the edit as caught. The link can be "
                             "wrong, so these rows never count in totals or the ledger.")
    replay.add_argument("--jobs", type=int, default=1,
                        help="Maximum replay workers (default 1). Extra build copies can make "
                             "parallel replay slower on small modules.")
    replay.add_argument("--path", action="append", default=[],
                        help="Limit note discovery to a repository-relative file or directory. Repeatable.")
    replay.add_argument("--test", action="append", default=[],
                        help="Replay only notes belonging to this exact test selector. Repeatable.")
    replay.add_argument("--engine", choices=("legacy", "ast-grep"), default="legacy")
    output = replay.add_mutually_exclusive_group()
    output.add_argument("--json", action="store_true")
    output.add_argument("--jsonl", action="store_true",
                        help="Flush each derived fault and completed note as a JSON event on stdout.")
    map_risk = commands.add_parser("risk", help="Rank source files by change history and usage.")
    map_risk.add_argument("--repo", default=".")
    map_risk.add_argument("--html")
    map_risk.add_argument("--json", action="store_true")
    map_risk.add_argument("--budget", default=12, type=int)
    lookup = commands.add_parser("props", help="Retrieve cited test properties.")
    query = lookup.add_mutually_exclusive_group(required=True)
    query.add_argument("family", nargs="?")
    query.add_argument("--search")
    lookup.add_argument("--json", action="store_true")
    slice_commands.add_commands(commands)
    options = parser.parse_args()
    # Reject invalid experiment bounds before creating or building a replay snapshot.
    if options.command == "catches" and options.candidate_budget < 1:
        parser.error("--candidate-budget must be at least 1")
    if options.command == "risk" and options.budget < 0:
        parser.error("--budget must be nonnegative")
    if options.command == "lint" and options.launch_budget < 1:
        parser.error("--launch-budget must be at least 1")
    if options.command == "lint" and not (options.paths or options.since):
        parser.error("lint requires paths or --since")
    if options.command == "rules" and options.lang and not options.rule:
        parser.error("--lang requires a rule")
    try:
        if hasattr(options, "slice_command"):
            return options.slice_command(options)
        parse = select_parser(getattr(options, "engine", "legacy"))
        if options.command == "lint":
            select = (history.ChangedTests(repo.root("."), options.since, parser=parse, include_extended=True)
                      if options.since else None)
            result = lint.find(options.paths or ["."], select=select, parser=parse, launch_budget=options.launch_budget)
            no_crash = 0
            if select is not None:
                no_crash = sum(row["rule"] == "no-crash" for rows in (result.findings, result.suppressed)
                               for row in rows)
            return print_findings(result.findings, options.json, suppressed=result.suppressed, no_crash=no_crash, skipped=result.skipped)
        if options.command == "log":
            return run_log(options, parse)
        if options.command == "witness":
            return print_findings(witness.find(options.paths, parser=parse), options.json)
        if options.command == "catches":
            rows = catches.run(options.repo, options.worktree, options.cmd,
                               build_command=options.build_cmd, parser=parse,
                               candidate_budget=options.candidate_budget, compile_task=options.compile_task,
                               selectors=options.test, paths=options.path, jobs=options.jobs, fault_sets=options.fault_sets,
                               handoff_credit=options.experimental_handoff_credit,
                               emit=print_event if options.jsonl else None)
            if options.jsonl:
                return replay_exit_code(rows)
            return print_replays(rows, options.json)
        if options.command == "risk":
            from . import risk

            snapshot = risk.map_risk(options.repo, options.budget)
            if options.html:
                risk.write_html(snapshot, options.html)
            if options.json:
                print(json.dumps(snapshot, indent=2))
            elif not options.html:
                print("Score  Fixes  Changes  Importers  Test refs  Test slots  File")
                for row in snapshot["files"]:
                    gap = " (gap)" if row["gap"] else ""
                    print("{score:>5}  {fixes:>5}  {churn:>7}  {importers:>9}  {test_refs:>9}  "
                          "{tests:>10}  {path}".format(**row) + gap)
        if options.command == "props":
            records = props.find(options.family, options.search)
            if options.json:
                print(json.dumps(records, indent=2))
            else:
                for record in records:
                    print("{id}  {variant}  {kind}\n  {law}".format(**record))
                    for citation in record["evidence"]:
                        print("  {source} ({section})".format(**citation))
        if options.command == "rules":
            print(rules.describe(options.rule, options.lang))
    except (OSError, ValueError, SyntaxError, subprocess.SubprocessError) as error:
        print(f"tq: {error}", file=sys.stderr)
        return 2
    return 0


def select_parser(engine):
    if engine == "legacy":
        return None
    try:
        from .ast_grep_lint import parse
    except ModuleNotFoundError as error:
        if error.name != "ast_grep_py":
            raise
        raise ValueError("--engine ast-grep requires the ast-grep-py package") from error
    return parse


def print_event(event):
    print(json.dumps(event), flush=True)


def print_replays(rows, as_json):
    if as_json:
        print(json.dumps(rows, indent=2))
    else:
        for row in rows:
            print("{path}:{line} {status} {test} {description}".format(**row))
            if row["detail"]:
                print(row["detail"])
            evidence = row.get("derived", row)
            for item in evidence.get("mutants", [row]):
                if item.get("fallback"):
                    print("Separate build", item.get("id", row["test"]), item["fallback"])
            for group in evidence.get("fault_sets", []):
                print("Fault set", ",".join(group["active"]), group["outcome"], group["test"])
    return replay_exit_code(rows)


def replay_exit_code(rows):
    statuses = {row["status"] for row in rows}
    if any(row.get("strategy") == "derived-source-v1" and row["status"] == "error" for row in rows):
        return 2
    gating = {row["status"] for row in rows if row.get("strategy") != "derived-source-v1"}
    if "green" in gating:
        return 1
    if statuses & {"error", "patch-failed"}:
        return 2
    return 3 if "inconclusive" in gating else 0


def run_log(options, parser):
    command = options.log_command
    try:
        repository = repo.root(getattr(options, "repo", "."))
    except subprocess.CalledProcessError as error:
        if command in {"record", "lint", "kill"}:
            raise ValueError(f"log {command} requires a Git worktree") from error
        repository = None
    main = repo.main_worktree(repository) if repository is not None else None
    local, shared = ledger_config.resolve(main, options.ledger, options.global_ledger)
    if command == "where":
        if options.json:
            print(json.dumps({"ledger": local.describe(), "global": shared.describe()}, indent=2))
        else:
            for label, location in (("Per-repository ledger", local), ("Global ledger", shared)):
                print(f"{label}: {location.path or 'none'} ({location.source})")
        return 0
    if command == "report":
        return report_log(options, local, shared)

    log = ledger.RepositoryLedger(local.path, shared.path, repository, main)
    if command == "record":
        diagnostics = []
        log.update(lambda existing: ledger.record(repository, main.name, options.since, existing,
                                                  diagnostics=diagnostics))
        return print_findings([], False, suppressed=[], skipped=[
            dict(rule="history", path=row["path"], reason=row["message"]) for row in diagnostics])
    elif command == "lint":
        select = history.ChangedTests(repository, options.since, parser=parser)
        owners = {}
        result = lint.find(options.paths, select=select, owners=owners, parser=parser)
        rows = result.findings + result.suppressed
        entries = list(ledger.lint_events(repository, main.name, rows, owners))
        log.write(entries)
        for row, entry in zip(rows, entries, strict=True):
            row.update(row=entry["row"], rule_version=entry["rule_version"])
        return print_findings(result.findings, options.json, suppressed=result.suppressed,
                              skipped=[row for row in result.skipped
                                       if Path(row["path"]).suffix in {".kt", ".kts", ".java"}])
    elif command == "verdict":
        log.update(lambda existing: [ledger.judgment(existing, options)])
    elif command == "import-verdicts":
        log.write(ledger.import_verdicts(options.file))
    elif command == "kill":
        rows, events = ledger.kill(repository, main.name, options.worktree, options.cmd)
        log.write(events)
        return print_replays(rows, False)
    return 0


def report_log(options, local, shared):
    if options.repository_filter is not None and not options.global_report:
        raise ValueError("log report --repo requires --global")
    location = shared if options.global_report else local
    if location.path is None:
        label = "global" if options.global_report else "per-repository"
        raise ValueError(f"{label} ledger path is unavailable ({location.source})")
    entries = ledger.Ledger(location.path).read()
    report = (ledger_report.summarize_global(entries, options.repository_filter)
              if options.global_report else ledger_report.summarize(entries))
    if options.json:
        print(json.dumps(report, indent=2, sort_keys=True))
    else:
        ledger_report.print_report(report)
        for repository, breakdown in report.get("repositories", {}).items():
            print(f"\nRepository: {repository}")
            ledger_report.print_report(breakdown)
    return 0
