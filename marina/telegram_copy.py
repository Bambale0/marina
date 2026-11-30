"""Display-only Telegram copy formatting; source content stays unchanged."""

import re

SEPARATOR = "━━━━━━━━━━━━━━"
SECTION = re.compile(r"^(?:🔹\s*ЧАСТЬ\s+\d+|🔍|🤝|💼|🔒|📲|🎁|💳)")
BULLET = re.compile(r"^(?:▫️?|▪️?|•|\d+[.)]\s)")
MARKER = re.compile(r"^(?:🔹|🔍|🤝|💼|🔒|📲|🎁|💳|⏱|📄|📋|💡|🛑)")
CARD = re.compile(r"^(?:🧸|🎒|📚|📱|🍼|🎓|🧠)")
PRICE = re.compile(r"\b\d{1,3}(?:[ \u00a0\u202f]\d{3})*\s*₽|\b\d+\s*₽")
DURATION = re.compile(r"\b\d+(?:[–-]\d+)?\s*(?:минут\w*|час\w*)\b", re.IGNORECASE)


def utf16_len(value):
    return len(value.encode("utf-16-le")) // 2


def structured_card(text):
    """Reflow the PDF-derived age cards, never their wording or prices."""
    if not CARD.match(text) or not (
        "🔹 ЧАСТЬ " in text or (len(text) > 400 and "▫" in text)
    ):
        return text
    if SEPARATOR in text:
        return text

    paragraphs = []
    current = ""
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            if current:
                paragraphs.append(current)
                current = ""
            continue
        if not current:
            current = line
            continue
        new_block = bool(MARKER.match(line) or BULLET.match(line))
        starts_sentence = line[0].isupper() or line.startswith("(")
        if starts_sentence and (
            current.endswith((".", "!", "?", ":"))
            or (not paragraphs and CARD.match(current))
            or current.startswith("🔹")
        ):
            new_block = True
        if new_block:
            paragraphs.append(current)
            current = line
        else:
            current += " " + line
    if current:
        paragraphs.append(current)

    blocks = []
    for paragraph in paragraphs:
        if SECTION.match(paragraph) and blocks:
            blocks.append(SEPARATOR)
        blocks.append(paragraph)
    styled = "\n\n".join(blocks)
    # Keep Telegram's length boundary safe even when adding visual separators.
    return styled if utf16_len(styled) <= 4096 else text


def bold_entities(text):
    """Build non-overlapping native Telegram entities in UTF-16 code units."""
    spans = []
    offset = 0
    for i, line in enumerate(text.split("\n")):
        stripped = line.strip()
        start = offset + len(line) - len(line.lstrip())
        end = start + len(stripped)
        if stripped and stripped != SEPARATOR:
            if (
                SECTION.match(stripped)
                or stripped.startswith("⏱")
                or (i == 0 and CARD.match(stripped))
            ):
                spans.append((start, end))
            elif BULLET.match(stripped) and ":" in stripped:
                colon = stripped.index(":")
                if colon <= 100:
                    spans.append((start, start + colon + 1))
            elif (
                i == 0 and "\n" in text and stripped.endswith(":") and len(stripped) <= 120
            ):
                spans.append((start, end))
        offset += len(line) + 1

    spans.extend((m.start(), m.end()) for m in PRICE.finditer(text))
    spans.extend((m.start(), m.end()) for m in DURATION.finditer(text))
    merged = []
    for start, end in sorted(spans):
        if merged and start < merged[-1][1]:
            merged[-1] = (merged[-1][0], max(end, merged[-1][1]))
        else:
            merged.append((start, end))
    return [
        {
            "type": "bold",
            "offset": utf16_len(text[:start]),
            "length": utf16_len(text[start:end]),
        }
        for start, end in merged
    ]


def style_message(method, data):
    if method not in ("sendMessage", "editMessageText"):
        return data
    text = data.get("text")
    if not isinstance(text, str) or not text or "entities" in data or "parse_mode" in data:
        return data
    # Avoid changing machine-readable snippets and existing explicit formatting.
    if text.lstrip().startswith(("{", "[", "```")):
        return data
    styled = structured_card(text)
    entities = bold_entities(styled)
    return {**data, "text": styled, "entities": entities} if entities else data
