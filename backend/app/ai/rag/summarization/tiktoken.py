from functools import lru_cache
import re
import unicodedata

_VOWELS = frozenset("aeiouyAEIOUY")
_TOKEN_SPAN_RE = re.compile(r" ?\S+|\s+")
_SUBTOKEN_RE = re.compile(r"[A-Za-z]+|[0-9]+|[^A-Za-z0-9]")
_CAMEL_SEG_RE = re.compile(r"[A-Z]?[a-z]+|[A-Z]+(?![a-z])")
_TRAILING_PUNCT = frozenset(".,;:!?)}\"'`")


def _has_natural_word_shape(word: str) -> bool:
    """Check whether an ASCII alpha token resembles a standard prose word."""
    n = len(word)
    if n > 16:
        return False
    if n >= 3 and not any(ch in _VOWELS for ch in word):
        return False
    consonants = 0
    for ch in word:
        if ch in _VOWELS:
            consonants = 0
        else:
            consonants += 1
            if consonants > 4:
                return False
    return True


def _chunk_str(prefix: str, text: str, step: int) -> list[str]:
    return [
        (prefix + text[i : i + step]) if i == 0 else text[i : i + step]
        for i in range(0, len(text), step)
    ]


def _chunk_shift_invariant_dense(prefix: str, text: str) -> list[str]:
    """Split high-entropy or multi-case ASCII runs without slice parity drift."""
    if not text:
        return []
    if text[0].isupper() and len(text) > 1 and text[1].islower():
        pieces = [prefix + text[0]]
        rest = text[1:]
        for i in range(0, len(rest), 2):
            pieces.append(rest[i : i + 2])
        return pieces
    if text.isupper():
        return _chunk_str(prefix, text, 1)
    return _chunk_str(prefix, text, 2)


def _split_non_ascii_char(ch: str) -> list[str]:
    """Conservatively count multi-byte symbols/control chars up to their UTF-8 byte weight."""
    cat = unicodedata.category(ch)
    byte_len = len(ch.encode("utf-8"))
    if byte_len >= 3 and cat[0] in ("S", "C"):
        return [ch] + [""] * (byte_len - 1)
    return [ch]


def _split_ascii_natural_word(lead: str, core: str) -> list[str]:
    if (core.islower() or core.istitle()) and _has_natural_word_shape(core):
        if len(core) <= 6 and (lead == " " or core.islower() or len(core) <= 5):
            return [lead + core]
        if len(core) <= 10:
            return _chunk_str(lead, core, 5)
        return _chunk_str(lead, core, 4)

    if core.isupper() and len(core) <= 4 and (lead == " " or len(core) <= 2):
        return [lead + core]

    if len(core) > 16:
        return _chunk_str(lead, core, 1)

    return _chunk_str(lead, core, 2)


def _split_mixed_body(lead: str, body: str) -> list[str]:
    pieces: list[str] = []
    parts = _SUBTOKEN_RE.findall(body)
    has_digits = any(ch.isdigit() for ch in body)
    has_upper = any(ch.isupper() for ch in body)
    has_lower = any(ch.islower() for ch in body)
    is_opaque_mixed = (has_digits and has_upper and has_lower and len(body) >= 12) or (
        len(body) >= 24 and has_upper and has_lower
    )

    for idx, part in enumerate(parts):
        prefix = lead if idx == 0 else ""
        if not part.isascii():
            if prefix:
                pieces.append(prefix)
            for ch in part:
                pieces.extend(_split_non_ascii_char(ch))
            continue

        if part.isdigit():
            pieces.extend(_chunk_str(prefix, part, 2))
            continue

        if part.isalpha():
            camel_segs = _CAMEL_SEG_RE.findall(part)
            is_multi_camel = len(camel_segs) >= 2
            for c_idx, cseg in enumerate(camel_segs):
                c_pref = prefix if c_idx == 0 else ""
                if (
                    not is_opaque_mixed
                    and not is_multi_camel
                    and (cseg.islower() or cseg.istitle())
                    and len(cseg) >= 4
                    and _has_natural_word_shape(cseg)
                ):
                    if len(cseg) <= 5 and (c_idx == 0 or cseg.islower()):
                        pieces.append(c_pref + cseg)
                    else:
                        pieces.extend(
                            _chunk_str(c_pref, cseg, 4 if len(cseg) >= 7 else 3)
                        )
                elif is_opaque_mixed or is_multi_camel:
                    pieces.extend(_chunk_shift_invariant_dense(c_pref, cseg))
                else:
                    pieces.extend(_chunk_str(c_pref, cseg, 2))
            continue

        pieces.append(prefix + part)

    return pieces


class LightweightTokenizer:
    """Lossless, conservative BPE-free token estimator preserving encode/decode contracts."""

    def encode(self, text: str) -> list[str]:
        if not text:
            return []

        pieces: list[str] = []
        for span in _TOKEN_SPAN_RE.findall(text):
            if span.isspace():
                step = 2 if ("\n" in span or "\r" in span) else 4
                for i in range(0, len(span), step):
                    pieces.append(span[i : i + step])
                continue

            lead = " " if span[0] == " " else ""
            body = span[1:] if lead else span

            core = body
            trail = ""
            if len(body) >= 2 and body[-1] in _TRAILING_PUNCT and body[:-1].isalpha():
                core, trail = body[:-1], body[-1]

            if core.isascii() and core.isalpha():
                pieces.extend(_split_ascii_natural_word(lead, core))
                if trail:
                    pieces.append(trail)
                continue

            pieces.extend(_split_mixed_body(lead, body))

        return pieces

    def decode(self, tokens: list[str]) -> str:
        return "".join(tokens)


@lru_cache(maxsize=1)
def get_tokenizer() -> LightweightTokenizer:
    return LightweightTokenizer()


def get_token_count(text: str) -> int:
    return len(get_tokenizer().encode(text))
