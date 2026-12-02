from dataclasses import dataclass


@dataclass(frozen=True)
class Comment:
    line: int
    column: int
    text: str
    standalone: bool
