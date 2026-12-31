"""Stand in for the `vitest` executable where Node is not installed.

It copies what vitest 3.2.4 and 5.1.2 were observed to do:
- `-t` is a regular expression searched in the full name. Version 3 joins the names with a space, 5 with ` > `.
- A pattern that matches no test skips them all and exits 0.
- A path argument selects every test file whose path contains it. No file is exit 1.
- A source file that does not parse fails the suite with exit 1 and no assertion.
- Each run writes caches under `node_modules` of the working directory.

Each fixture gives a case's names, the product text it needs, and a marker inside its registration.
The JSON reporter locates the marker without consulting tq's parser.
"""
import json
from pathlib import Path
import re
import sys

settings = json.loads((Path(__file__).parent / "vitest-cases.json").read_text())
pattern, filters, output = None, [], None
arguments = iter(sys.argv[1:])
for argument in arguments:
    if argument in {"-t", "--testNamePattern"}:
        pattern = next(arguments)
    elif argument.startswith(("-t=", "--testNamePattern=")):
        pattern = argument.split("=", 1)[1]
    elif argument.startswith("--outputFile="):
        output = Path(argument.split("=", 1)[1])
    elif not argument.startswith("-") and argument != "run":
        filters.append(argument)

here = Path.cwd()
cache = here / "node_modules" / ".vite" / "vitest" / "results.json"
cache.parent.mkdir(parents=True, exist_ok=True)
cache.write_text("{}")
with open(settings["log"], "a") as log:
    log.write(json.dumps({"cwd": str(here), "cache": str(cache), "arguments": sys.argv[1:]}) + "\n")

files = {name: cases for name, cases in settings["files"].items()
         if (here / name).is_file()
         and (not filters or any(text in str(here / name) for text in filters))}
if not files:
    print("No test files found, exiting with code 1")
    sys.exit(1)

passed = failed = skipped = broken = 0
results = []
for name, cases in files.items():
    assertions = []
    results.append({"name": str(here / name), "assertionResults": assertions})
    text = (here / name).read_text()
    if any(re.search(r"=> *;", (here / source).read_text()) for _, source, _, _ in cases):
        print(f" FAIL  {name} [ {name} ]\nError: Transform failed with 1 error:\n\n[PARSE_ERROR] Unexpected token")
        broken += 1
        continue
    for names, source, needed, marker in cases:
        title = settings["separator"].join(names)
        messages = []
        if pattern is not None and not re.search(pattern, title):
            skipped += 1
            status = "skipped"
        elif needed in (here / source).read_text():
            passed += 1
            status = "passed"
        else:
            failed += 1
            status = "failed"
            messages.append(f"AssertionError: expected 10 to be 21 // Object.is equality\n    at {here / source}:1:1")
            print(f" FAIL  {name} > {' > '.join(names)}\n{messages[0]}")
        case = {"status": status, "failureMessages": messages}
        if "--includeTaskLocation" in sys.argv:
            prefix = text[:text.index(marker)]
            column = len(prefix.rsplit("\n", 1)[-1].encode("utf-16-le")) // 2 + 1
            case["location"] = {"line": prefix.count("\n") + 1, "column": column}
        assertions.append(case)
if output and "--reporter=json" in sys.argv:
    output.write_text(json.dumps({"success": not (failed or broken), "testResults": results}))
    sys.exit(1 if failed or broken else 0)
counts = [f"{count} {word}" for count, word in ((failed, "failed"), (passed, "passed"), (skipped, "skipped")) if count]
print(f"\n      Tests  {' | '.join(counts) or 'no tests'} ({passed + failed + skipped})")
sys.exit(1 if failed or broken else 0)
