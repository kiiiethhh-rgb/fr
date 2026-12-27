import re
import unicodedata

# Common look-alike characters people use to dodge filters
LOOKALIKES = {"a": "a4@", "b": "b8", "e": "e3", "g": "g9", "i": "i1!|",
              "l": "l1|", "o": "o0", "s": "s5$", "t": "t7+"}


def normalize(text):
    """Lowercase, remove accents and invisible characters."""
    text = unicodedata.normalize("NFKD", text)
    text = "".join(c for c in text if unicodedata.category(c) not in ("Mn", "Cf"))
    return text.lower()


def build_pattern(word):
    parts = [f"[{re.escape(LOOKALIKES.get(c, c))}]+" for c in normalize(word)]
    # Allows "b.a.d" or "b a d", but won't match inside a longer, innocent word
    body = r"[\W_]*".join(parts)
    return re.compile(rf"(?<![a-z0-9]){body}(?:[\W_]*[s5$]+)?(?![a-z0-9])")


def load_patterns(path="slurs.txt"):
    with open(path, encoding="utf-8") as f:
        words = [line.strip() for line in f]
    return [build_pattern(w) for w in words if w and not w.startswith("#")]


def contains_slur(text, patterns):
    text = normalize(text)
    return any(p.search(text) for p in patterns)
