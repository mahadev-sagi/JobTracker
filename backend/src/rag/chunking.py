"""
Text preparation for retrieval: cleaning email bodies and chunking.

Chunks are packed from whole paragraphs where possible so each one reads as a
coherent passage; only paragraphs longer than the target are split further,
on sentence then whitespace boundaries. Consecutive chunks share a short tail
so a fact straddling a boundary still appears intact in one of them.
"""

from __future__ import annotations

import re

_PARAGRAPH_RE = re.compile(r"\n\s*\n")
_SENTENCE_END_RE = re.compile(r"(?<=[.!?])\s+")

_WROTE_RE = re.compile(r"^\s*On\b.{0,300}?\bwrote:\s*$", re.IGNORECASE)
_WROTE_START_RE = re.compile(r"^\s*On\b", re.IGNORECASE)
_ORIGINAL_RE = re.compile(
    r"^\s*-{2,}\s*(Original Message|Forwarded message)\s*-{2,}\s*$", re.IGNORECASE
)
_HEADER_RE = re.compile(r"^\s*(From|Sent|To|Cc|Subject|Date):\s", re.IGNORECASE)
_SIG_DELIM_RE = re.compile(r"^--\s?$")
_MOBILE_SIG_RE = re.compile(
    r"^\s*(Sent from my (iPhone|iPad|Android|Galaxy|mobile)|Get Outlook for \w+).*$",
    re.IGNORECASE,
)


def _is_wrote_line(lines: list[str], i: int) -> bool:
    """Gmail wraps long "On ... wrote:" attributions over up to 3 lines."""
    if not _WROTE_START_RE.match(lines[i]):
        return False
    for span in (1, 2, 3):
        joined = " ".join(s.strip() for s in lines[i : i + span])
        if _WROTE_RE.match(joined):
            return True
    return False


def _is_outlook_header_block(lines: list[str], i: int) -> bool:
    """A "From: ... / Sent: ..." block: From followed by Sent/Date nearby."""
    if not re.match(r"^\s*From:\s", lines[i], re.IGNORECASE):
        return False
    window = lines[i + 1 : i + 6]
    return any(re.match(r"^\s*(Sent|Date):\s", ln, re.IGNORECASE) for ln in window)


def clean_email_body(text: str) -> str:
    """Strip quoted reply chains and common signatures from an email body.

    Everything from the first reply marker onward is dropped, since what
    follows is earlier mail that is (or should be) indexed on its own.
    """
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    kept: list[str] = []
    for i, line in enumerate(lines):
        if (
            _is_wrote_line(lines, i)
            or _ORIGINAL_RE.match(line)
            or _is_outlook_header_block(lines, i)
            or _SIG_DELIM_RE.match(line)
            or _MOBILE_SIG_RE.match(line)
        ):
            break
        if line.lstrip().startswith(">"):
            continue
        kept.append(line)
    return "\n".join(kept).strip()


def _split_long(paragraph: str, target: int) -> list[str]:
    """Split one over-long paragraph into pieces of at most ``target``."""
    pieces: list[str] = []
    current = ""
    for sentence in _SENTENCE_END_RE.split(paragraph):
        while len(sentence) > target:
            # No sentence boundary in reach: cut on whitespace, else hard cut.
            cut = sentence.rfind(" ", 0, target + 1)
            if cut <= 0:
                cut = target
            head, sentence = sentence[:cut].strip(), sentence[cut:].strip()
            if current:
                pieces.append(current)
                current = ""
            if head:
                pieces.append(head)
        if not sentence:
            continue
        if current and len(current) + 1 + len(sentence) > target:
            pieces.append(current)
            current = sentence
        else:
            current = f"{current} {sentence}" if current else sentence
    if current:
        pieces.append(current)
    return pieces


def _overlap_tail(text: str, overlap: int) -> str:
    """Last ~``overlap`` characters of ``text``, starting at a word boundary."""
    if overlap <= 0 or len(text) <= overlap:
        return text if overlap > 0 else ""
    tail = text[-overlap:]
    space = tail.find(" ")
    if 0 <= space < len(tail) - 1 and text[-overlap - 1] != " ":
        tail = tail[space + 1 :]
    return tail.strip()


def chunk_text(text: str, target: int = 800, overlap: int = 150) -> list[str]:
    """Split ``text`` into chunks of roughly ``target`` characters.

    A chunk is at most ``target`` characters of new content plus up to
    ``overlap`` characters carried over from the previous chunk. Never returns
    empty strings; whitespace-only input gives ``[]``.
    """
    if target <= 0:
        raise ValueError("target must be positive")
    overlap = max(0, min(overlap, target // 2))
    text = text.replace("\r\n", "\n").replace("\r", "\n")

    units: list[str] = []
    for para in _PARAGRAPH_RE.split(text):
        para = para.strip()
        if not para:
            continue
        units.extend(_split_long(para, target) if len(para) > target else [para])

    bodies: list[str] = []
    current = ""
    for unit in units:
        if current and len(current) + 2 + len(unit) > target:
            bodies.append(current)
            current = unit
        else:
            current = f"{current}\n\n{unit}" if current else unit
    if current:
        bodies.append(current)

    chunks: list[str] = []
    for i, body in enumerate(bodies):
        if i > 0 and overlap:
            tail = _overlap_tail(bodies[i - 1], overlap)
            if tail:
                body = f"{tail}\n\n{body}"
        chunks.append(body)
    return [c for c in chunks if c.strip()]
