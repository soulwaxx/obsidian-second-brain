"""Lexical keys only; never use normalized text for source coordinates."""
import re
import unicodedata

WORD = re.compile(r"[\w]+", re.UNICODE)
# Han (including extensions), Hiragana, Katakana, and Hangul syllables/jamo.
CJK = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\U00020000-\U000323af\u3040-\u30ff\u31f0-\u31ff\u1100-\u11ff\u3130-\u318f\uac00-\ud7af]+")


def camel_parts(word):
    start = 0
    for i in range(1, len(word)):
        previous, char = word[i - 1], word[i]
        if ((previous.islower() or previous.isdigit()) and char.isupper()
                or previous.isupper() and char.isupper() and i + 1 < len(word) and word[i + 1].islower()):
            yield word[start:i]
            start = i
    yield word[start:]


def normalize(text):
    return unicodedata.normalize("NFKC", text).casefold()


def token_parts(text):
    """Yield each normalized whole word and its actual sub-token aliases."""
    for match in WORD.finditer(unicodedata.normalize("NFKC", text)):
        word = match.group()
        whole = word.casefold()
        parts = []
        start = 0
        for run in CJK.finditer(word):
            parts.extend(list(camel_parts(piece)) for piece in word[start:run.start()].split("_"))
            chars = run.group().casefold()
            parts.append([chars] if len(chars) == 1 else [chars[i:i + 2] for i in range(len(chars) - 1)])
            start = run.end()
        parts.extend(list(camel_parts(piece)) for piece in word[start:].split("_"))
        yield whole, [part.casefold() for group in parts for part in group if part and part.casefold() != whole]


def whole_tokens(text):
    return [match.group().casefold() for match in WORD.finditer(unicodedata.normalize("NFKC", text))]


def tokens(text):
    return [token for whole, aliases in token_parts(text) for token in [whole, *aliases]]


def split_tokens(text):
    """Collect whole words and aliases from a single pass over a source view."""
    whole, aliases = [], []
    for word, parts in token_parts(text):
        whole.append(word)
        aliases.extend(parts)
    return whole, aliases
