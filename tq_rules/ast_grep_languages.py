"""Source suffixes recognized by the optional ast-grep engine."""

ECMASCRIPT_LANGUAGES = {
    ".ts": "typescript",
    ".tsx": "tsx",
    ".mts": "typescript",
    ".cts": "typescript",
    ".js": "javascript",
    ".jsx": "javascript",
    ".mjs": "javascript",
    ".cjs": "javascript",
}
ECMASCRIPT_OUTPUT = {"node_modules", "dist", "build", "coverage"}

JVM_LANGUAGES = {".kt": "kotlin", ".kts": "kotlin", ".java": "java"}
C_LANGUAGES = {".c": "c", ".h": "c"}
# Every language beyond the legacy Python and Rust readers, by file suffix.
EXTENDED_LANGUAGES = ECMASCRIPT_LANGUAGES | JVM_LANGUAGES | C_LANGUAGES | {".dart": "dart"}
