import re


ZERO_WIDTH_CHARS = re.compile(r"[\u200b\u200c\u200d\ufeff]")
INLINE_SPACES = re.compile(r"[ \t\u00a0\u3000]+")
SPACE_BEFORE_LINE_BREAK = re.compile(r"[ \t]+\n")
LINE_BREAK_BEFORE_SPACE = re.compile(r"\n[ \t]+")
LINE_BREAK = re.compile(r"\n+")
SENTENCE_END = re.compile(r"((?:[。？！!?]+|(?<!\d)\.(?!\d))[”’\"']*)")
DOT_LEADER = re.compile(r"\.{3,}")

PUNCTUATION_MAP = {
    "｡": "。",
    "．": "。",
    "?": "？",
    "!": "！",
}


def normalize_text(text: str) -> str:
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    normalized = ZERO_WIDTH_CHARS.sub("", normalized)
    normalized = "".join(PUNCTUATION_MAP.get(char, char) for char in normalized)
    normalized = INLINE_SPACES.sub(" ", normalized)
    normalized = SPACE_BEFORE_LINE_BREAK.sub("\n", normalized)
    return LINE_BREAK_BEFORE_SPACE.sub("\n", normalized).strip(" ")


def normalize_inline_text(text: str) -> str:
    normalized = normalize_text(text)
    return LINE_BREAK.sub(" ", normalized).strip(" ")


def split_sentence_text(text: str) -> list[str]:
    normalized = normalize_inline_text(text)
    sentence_scan_text = DOT_LEADER.sub(
        lambda match: " " * len(match.group()),
        normalized,
    )
    sentences: list[str] = []
    start = 0
    for match in SENTENCE_END.finditer(sentence_scan_text):
        end = match.end()
        sentence = normalized[start:end].strip(" ")
        if sentence and any(char.isalnum() for char in sentence):
            sentences.append(sentence)
        start = end
    tail = normalized[start:].strip(" ")
    if tail and any(char.isalnum() for char in tail):
        sentences.append(tail)
    return sentences
