"""
Structure-aware chunking for saved items.

Saved items are mostly Markdown articles (headings, paragraphs, lists) and
YouTube transcripts. Chunks follow that structure instead of cutting every N
words:

  - Text is split into blocks at blank lines. Markdown headings start a new
    section; each chunk records the heading path it starts in
    ("Guide > Step 1"), which is added to the embedding input.
  - Blocks are packed into chunks of about CHUNK_TARGET_WORDS words. A chunk
    ends at a heading when it is already half full, so sections stay together.
  - A block that is too long on its own (or a transcript with no paragraphs)
    is split at sentence ends, never mid-sentence unless one sentence is huge.
  - Consecutive chunks overlap by up to CHUNK_OVERLAP_WORDS words of whole
    paragraphs or sentences.
  - Stored text is readable: Markdown links become their link text, images
    their alt text, and divider lines are dropped. Paragraph breaks are kept.

Word counts are of the readable text (about 1.3 Gemini tokens per word), so
a 400-word target is roughly 500 tokens, well under the embedding model's
8,192-token input limit.
"""
import logging
import re
from dataclasses import dataclass
from typing import List, Tuple

logger = logging.getLogger(__name__)

# Bump when chunk boundaries or stored text change, so reembed_chunks.py
# knows which items to redo.
CHUNKER_VERSION = "structured-v1"

CHUNK_TARGET_WORDS = 400
CHUNK_OVERLAP_WORDS = 60
# A single block over this size is split at sentence ends.
_MAX_BLOCK_FACTOR = 1.25
# Start a new chunk at a heading once the current one is this full.
_HEADING_BREAK_FACTOR = 0.5
# A final chunk smaller than this is merged into the previous chunk.
_MIN_LAST_FACTOR = 0.25

_HEADING_RE = re.compile(r"^(#{1,6})\s+(.*?)\s*#*\s*$")
_RULE_RE = re.compile(r"^\s*([-*_]\s*){3,}$")
_IMAGE_RE = re.compile(r"!\[([^\]]*)\]\([^)]*\)")
_LINK_RE = re.compile(r"\[([^\]]*)\]\([^)]*\)")
_BARE_URL_RE = re.compile(r"<?https?://[^\s>)]+>?")
_EMPHASIS_RE = re.compile(r"(\*{1,3}|_{2,3}|`+)")
_SENTENCE_END_RE = re.compile(r"(?<=[.!?…])[\"'”’)\]]*\s+(?=[\"'“‘(\[]*[A-Z0-9>])")
_TERMINAL_CHARS = ".!?…:;\"'”’)]"


@dataclass
class Chunk:
    text: str
    section: str = ""


def to_readable(text: str) -> str:
    """Drop Markdown link targets, images and emphasis; keep line breaks."""
    text = _IMAGE_RE.sub(lambda m: m.group(1), text)
    text = _LINK_RE.sub(lambda m: m.group(1), text)
    text = _BARE_URL_RE.sub("", text)
    text = _EMPHASIS_RE.sub("", text)
    lines = [" ".join(line.split()) for line in text.split("\n")]
    return "\n".join(line for line in lines if line and not _RULE_RE.match(line))


def count_words(text: str) -> int:
    return len(text.split())


def _blocks(text: str) -> List[Tuple[str, str]]:
    """
    Split text into (section, block) pairs. A block of None marks a heading.
    """
    path = {}
    out: List[Tuple[str, str]] = []

    def section() -> str:
        return " > ".join(path[k] for k in sorted(path) if path[k])

    for raw in re.split(r"\n\s*\n", text):
        body: List[str] = []
        for line in raw.strip().split("\n"):
            match = _HEADING_RE.match(line.strip())
            if match:
                if body:
                    out.append((section(), "\n".join(body)))
                    body = []
                level = len(match.group(1))
                path = {k: v for k, v in path.items() if k < level}
                path[level] = to_readable(match.group(2)).replace("\n", " ")
                out.append((section(), None))
            else:
                body.append(line)
        if body:
            readable = to_readable("\n".join(body))
            if readable:
                out.append((section(), readable))
    has_headings = any(block is None for _, block in out)
    return _join_broken_paragraphs(out, has_headings)


def _join_broken_paragraphs(blocks, has_headings: bool):
    """
    Rejoin blocks that were split mid-sentence. Transcripts break paragraphs
    on time, not meaning. A block that does not end a sentence is joined to
    the next block in the same section when the next one starts lowercase,
    or, in a document with no headings (such as a transcript), always.
    """
    out = []
    for section, block in blocks:
        if (
            out
            and block is not None
            and out[-1][1] is not None
            and out[-1][0] == section
            and out[-1][1][-1] not in _TERMINAL_CHARS
            and (block[0].islower() or not has_headings)
        ):
            out[-1] = (section, out[-1][1] + " " + block)
        else:
            out.append((section, block))
    return out


def _split_sentences(block: str, max_words: int) -> List[str]:
    """Split a block at sentence ends; hard-split any sentence over max_words."""
    units: List[str] = []
    for sentence in _SENTENCE_END_RE.split(block):
        sentence = sentence.strip()
        if not sentence:
            continue
        words = sentence.split()
        if len(words) <= max_words:
            units.append(sentence)
        else:
            units.extend(" ".join(words[i:i + max_words]) for i in range(0, len(words), max_words))
    return units


def _overlap_tail(pieces: List[str], overlap: int) -> List[str]:
    """Trailing whole paragraphs (or, failing that, sentences) up to `overlap` words."""
    tail: List[str] = []
    used = 0
    for piece in reversed(pieces):
        words = count_words(piece)
        if used + words > overlap:
            break
        tail.insert(0, piece)
        used += words
    if not tail and pieces:
        sentences: List[str] = []
        for sentence in reversed(_split_sentences(pieces[-1], overlap)[1:]):
            words = count_words(sentence)
            if used + words > overlap:
                break
            sentences.insert(0, sentence)
            used += words
        if sentences:
            tail = [" ".join(sentences)]
    return tail


def chunk_document(
    text: str,
    target_words: int = CHUNK_TARGET_WORDS,
    overlap_words: int = CHUNK_OVERLAP_WORDS,
) -> List[Chunk]:
    """Split a document into structure-aware, overlapping chunks."""
    if target_words <= 0:
        raise ValueError(f"target_words must be positive, got {target_words}")
    if overlap_words < 0 or overlap_words >= target_words:
        raise ValueError(f"overlap_words must be in [0, {target_words}), got {overlap_words}")
    if not text or not text.strip():
        return []

    max_block = int(target_words * _MAX_BLOCK_FACTOR)
    pieces: List[Tuple[str, str]] = []
    for section, block in _blocks(text):
        if block is None:
            pieces.append((section, None))
        elif count_words(block) > max_block:
            pieces.extend((section, s) for s in _split_sentences(block, target_words // 2))
        else:
            pieces.append((section, block))

    chunks: List[Chunk] = []
    current: List[str] = []
    current_words = 0
    current_section = ""

    def flush(keep_overlap: bool):
        nonlocal current, current_words
        if current:
            chunks.append(Chunk(text="\n\n".join(current), section=current_section))
        current = _overlap_tail(current, overlap_words) if keep_overlap else []
        current_words = sum(count_words(p) for p in current)

    for section, piece in pieces:
        if piece is None:
            if current_words >= target_words * _HEADING_BREAK_FACTOR:
                flush(keep_overlap=False)
            if not current:
                current_section = section
            continue
        words = count_words(piece)
        if current and current_words + words > target_words:
            flush(keep_overlap=True)
            current_section = section
        if not current:
            current_section = section
        current.append(piece)
        current_words += words
    flush(keep_overlap=False)

    if len(chunks) > 1 and count_words(chunks[-1].text) < target_words * _MIN_LAST_FACTOR:
        last = chunks.pop()
        chunks[-1].text += "\n\n" + last.text

    logger.info(f"Chunked {count_words(text)} words into {len(chunks)} chunks")
    return chunks


def chunk_text(
    text: str,
    chunk_size: int = CHUNK_TARGET_WORDS,
    overlap: int = CHUNK_OVERLAP_WORDS,
) -> List[str]:
    """Chunk texts only (see chunk_document)."""
    return [chunk.text for chunk in chunk_document(text, chunk_size, overlap)]


def estimate_token_count(text: str) -> int:
    """Approximate token count by whitespace-separated words."""
    if not text or not text.strip():
        return 0
    return len(text.split())
