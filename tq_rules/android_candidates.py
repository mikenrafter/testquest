"""Literal Gradle source sets and Android components used by Kotlin tests."""

from pathlib import Path
import os
import re
from xml.parsers import expat

from .ast_grep import children, query
from .ast_grep_jvm import parse_syntax


def production_roots(module, directory, gaps):
    roots = {module / "src/main"}
    build = module / "build.gradle.kts"
    if not build.is_file() or build.resolve() != build:
        return roots
    syntax = parse_syntax(build.read_text(encoding="utf-8"), "kotlin")
    for call in query(syntax.root, "call_expression"):
        head = children(call)[0].text()
        if not re.search(r"(?:kotlin|java)\.srcDirs?$", head):
            continue
        scopes = [parent.text().split("{", 1)[0].strip() for parent in call.ancestors()
                  if parent.kind() == "call_expression"]
        name = ".".join([*reversed(scopes), head])
        if not re.search(r'(?:^|\.)sourceSets(?:\.(?:main|getByName\("main"\)|named\("main"\))|\["main"\])\.(?:java|kotlin)\.srcDirs?$', name):
            continue
        for arg in query(children(call)[-1], "value_argument"):
            if not re.fullmatch(r'"[^"$\\]+"', arg.text()):
                continue
            path = module / arg.text()[1:-1]
            root = path.resolve()
            if (not root.is_relative_to(directory) or root != Path(os.path.abspath(path))
                    or root == module or root == directory):
                gaps.append(f"Unsupported source root: {arg.text()}")
            elif root.is_dir():
                roots.add(root)
    return roots


def manifest_edits(directory, module, body):
    literals = {node.text()[1:-1] for node in query(body, "string_literal")}
    for name in sorted(literals):
        if Path(name).name != "AndroidManifest.xml" or Path(name).is_absolute():
            continue
        path = (module / name).resolve()
        if not path.is_relative_to(directory) or not path.is_file():
            continue
        blob = path.read_bytes()
        parser = expat.ParserCreate(namespace_separator=" ")
        android = "http://schemas.android.com/apk/res/android "
        edits = []

        def component(tag, attrs):
            if tag not in {"service", "activity", "provider", "receiver", "activity-alias"}:
                return
            target = attrs.get(android + "name")
            if not target or target not in literals:
                return
            start = parser.CurrentByteIndex
            match = re.compile(rb"""<(?:[^>'"]|"[^"]*"|'[^']*')*>""").match(blob, start)
            if not match:
                return
            end = match.end()
            for attr in re.finditer(rb"""\s+android:(exported|process)\s*=\s*(["'])(.*?)\2""", match[0]):
                if attr[1] == b"exported" and attr[3] in (b"true", b"false"):
                    after = "true" if attr[3] == b"false" else "false"
                    edits.append((target, start + attr.start(3), start + attr.end(3), after, "flip-exported"))
                elif attr[1] == b"process":
                    edits.append((target, start + attr.start(), start + attr.end(), "", "remove-process"))
            if not match[0].endswith(b"/>"):
                closing = re.compile(rb"</" + tag.encode() + rb"\s*>").search(blob, end)
                if closing is None:
                    return
                end = closing.end()
            edits.append((target, start, end, "", "drop-component"))

        parser.StartElementHandler = component
        try:
            parser.Parse(blob, True)
        except expat.ExpatError:
            continue
        for target, start, end, after, operator in edits:
            yield path, blob, target, start, end, after, operator
