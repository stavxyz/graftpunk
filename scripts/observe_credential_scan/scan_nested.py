"""Second pass: credential fields at ANY depth of a request body.

scan_har.py reads only a JSON body's top-level keys, so a nested
{"user": {"password": ...}} login body escapes it. This walks the whole tree,
and also catches a urlencoded body whose field name is bracketed
(session[password]). Prints field path, value length and a sha256 prefix only.
"""
import hashlib
import json
import re
import sys
import urllib.parse

SECRET = re.compile(r"pass|secret|credential", re.I)
INERT_SHAPE = re.compile(r"^[\*\[\]<>_-]*(redacted|null|none|undefined)[\*\[\]<>_-]*$", re.I)


def inert(value):
    stripped = value.strip()
    if not stripped or INERT_SHAPE.match(stripped):
        return True
    return set(stripped) <= set("*xX-_. ")


def walk(node, path=""):
    """Yield (dotted path, string value) for every leaf."""
    if isinstance(node, dict):
        for key, value in node.items():
            yield from walk(value, f"{path}.{key}" if path else str(key))
    elif isinstance(node, list):
        for index, value in enumerate(node):
            yield from walk(value, f"{path}[{index}]")
    elif isinstance(node, str):
        yield path, node


def leaves(post):
    text = post.get("text") or ""
    for param in post.get("params") or ():
        yield param.get("name", ""), param.get("value", "") or ""
    if text.lstrip()[:1] in "{[":
        try:
            yield from walk(json.loads(text))
        except (ValueError, TypeError):
            pass
    if "=" in text and not text.lstrip().startswith("{"):
        for name, values in urllib.parse.parse_qs(text, keep_blank_values=True).items():
            yield name, values[0] if values else ""


found = 0
for path in sys.argv[1:]:
    try:
        with open(path, encoding="utf-8", errors="replace") as handle:
            har = json.load(handle)
    except (OSError, ValueError):
        print(f"UNREADABLE {path}")
        continue
    for index, entry in enumerate(har.get("log", {}).get("entries", ())):
        request = entry.get("request", {})
        post = request.get("postData") or {}
        if not post:
            continue
        for name, value in leaves(post):
            if len(name) > 60 or not SECRET.search(name) or inert(value):
                continue
            found += 1
            print(
                f"LIVE  {path}  entry[{index}]  {request.get('url', '?')[:80]}  "
                f"path={name!r} len={len(value.strip())} "
                f"sha256={hashlib.sha256(value.strip().encode()).hexdigest()[:8]}"
            )
print(f"\nLIVE credential leaves at any depth: {found}")
