"""Conservative PostgreSQL-style extraction for architecture impact reports."""
from __future__ import annotations

import re

TOKEN = re.compile(
    r"\s+|--[^\n]*|/\*|\$[A-Za-z_][A-Za-z_0-9]*\$|\$\$|"
    r"(?i:e)'(?:\\.|''|[^'\\])*'|'(?:''|[^'])*'|\"(?:\"\"|[^\"])*\"|"
    r"[A-Za-z_][A-Za-z_0-9$]*|.",
    re.DOTALL,
)
COMMENT_DELIMITER = re.compile(r"/\*|\*/")
IDENTIFIER = re.compile(r'[a-z_][a-z_0-9$]*|"(?:""|[^"])*"')


def statements(source: str):
    """Discard comments and mask literals before recognizing statements."""
    tokens = []
    position = 0
    while position < len(source):
        match = TOKEN.match(source, position)
        token = match[0]
        position = match.end()
        if token.isspace() or token.startswith("--"):
            continue
        if token == "/*":
            depth = 1
            for delimiter in COMMENT_DELIMITER.finditer(source, position):
                depth += 1 if delimiter[0] == "/*" else -1
                if depth == 0:
                    position = delimiter.end()
                    break
            if depth:
                raise ValueError("unterminated SQL comment")
            continue
        if token.startswith("$") and token.endswith("$") and len(token) > 1:
            end = source.find(token, position)
            if end < 0:
                raise ValueError("unterminated SQL dollar quote")
            position = end + len(token)
            token = "<literal>"
        elif token in {"'", '"', "\\"}:
            raise ValueError("unsupported or unterminated SQL quote")
        elif "'" in token and not token.startswith('"'):
            token = "<literal>"
        elif not token.startswith('"'):
            token = token.lower()
        if token == ";":
            if tokens:
                yield tokens
                tokens = []
        else:
            tokens.append(token)
    if tokens:
        yield tokens


def relation(tokens: list[str], offset: int) -> tuple[str | None, int]:
    parts = []
    while offset < len(tokens) and IDENTIFIER.fullmatch(tokens[offset]):
        parts.append(tokens[offset])
        offset += 1
        if offset >= len(tokens) or tokens[offset] != ".":
            if len(parts) <= 2:
                return ".".join(parts), offset
            break
        offset += 1
    return None, offset


def scan_sql(source: str) -> tuple[set[str], set[str], set[str]]:
    definitions = set()
    references = set()
    gaps = set()
    try:
        for tokens in statements(source):
            start = 2
            if tokens[:2] == ["create", "table"]:
                kind = "table"
                if tokens[start:start + 3] == ["if", "not", "exists"]:
                    start += 3
            elif tokens[:2] == ["create", "view"]:
                kind = "view"
            elif tokens[:4] == ["create", "or", "replace", "view"]:
                kind = "view"
                start = 4
            else:
                gaps.add("unsupported_sql_statement")
                continue
            name, end = relation(tokens, start)
            if not name:
                gaps.add("unsupported_sql_statement")
                continue
            tail = tokens[end:]
            if kind == "table" and tail[:1] == ["("] and tail[-1:] == [")"]:
                markers = {"references"}
            elif kind == "view" and tail[:2] == ["as", "select"]:
                # Subqueries, CTEs and set operations are outside the subset.
                unsupported = {"(", ")", "select", "with", "union", "intersect", "except"}
                if unsupported.intersection(tail[2:]) or tail.count("from") > 1:
                    gaps.add("unsupported_sql_select")
                    continue
                markers = {"from", "join"}
                # Reject implicit comma joins. A comma in the projection is fine.
                if "from" in tail and "," in tail[tail.index("from"):]:
                    gaps.add("unsupported_sql_select")
                    continue
            else:
                gaps.add("unsupported_sql_statement")
                continue
            definitions.add(name)
            for index, token in enumerate(tail):
                if token in markers:
                    target, _ = relation(tail, index + 1)
                    if target is None:
                        gaps.add("unsupported_sql_relation")
                    else:
                        references.add(target)
    except ValueError:
        return set(), set(), {"unsupported_sql_lexing"}
    return definitions, references, gaps
