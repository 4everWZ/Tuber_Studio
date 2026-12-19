import hashlib
import unicodedata


def _content_hash(text):
    # Whitespace, width/case and punctuation changes cannot evade duplicate checks.
    text = unicodedata.normalize("NFKC", text).casefold()
    return hashlib.sha256(
        "".join(c for c in text if not c.isspace() and not unicodedata.category(c).startswith("P")).encode()
    ).hexdigest()
