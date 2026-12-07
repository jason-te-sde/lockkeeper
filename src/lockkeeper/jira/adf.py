"""Convert between plain text and Atlassian Document Format."""

from __future__ import annotations

from lockkeeper.jira.model import JSON


def to_adf(text: str) -> dict[str, JSON]:
    """Build an ADF document with one paragraph per block of text.

    Blocks are separated by blank lines. A newline inside a block becomes a hard break.
    """
    paragraphs: list[JSON] = []
    for block in text.replace("\r\n", "\n").split("\n\n"):
        lines = block.strip("\n").split("\n") if block.strip() else []
        if not lines:
            continue
        nodes: list[JSON] = []
        for i, line in enumerate(lines):
            if i:
                nodes.append({"type": "hardBreak"})
            if line:
                nodes.append({"type": "text", "text": line})
        paragraphs.append({"type": "paragraph", "content": nodes})
    return {"type": "doc", "version": 1, "content": paragraphs}


def _flatten(node: JSON) -> str:
    if not isinstance(node, dict):
        return ""
    kind = node.get("type")
    if kind == "text":
        text = node.get("text")
        return text if isinstance(text, str) else ""
    if kind == "hardBreak":
        return "\n"
    children = node.get("content")
    if not isinstance(children, list):
        return ""
    parts = [_flatten(c) for c in children]
    if kind in ("bulletList", "orderedList", "doc"):
        return "\n\n".join(p for p in parts if p)
    if kind == "listItem":
        return "\n".join(p for p in parts if p)
    return "".join(parts)


def to_text(doc: JSON) -> str:
    """Flatten an ADF document to text.

    Text nodes are concatenated, top-level blocks are joined by a blank line, and unknown nodes
    contribute the text of their children. Anything that is not a document gives "".
    """
    if not isinstance(doc, dict):
        return ""
    return _flatten(doc)
