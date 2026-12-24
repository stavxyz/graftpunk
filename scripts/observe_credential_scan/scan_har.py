"""Report HAR entries whose request body carries a credential-looking field.

Prints the field NAME, the value's length and a short sha256 prefix -- never the
value itself, so two captures can be told apart without disclosing either.
"""
import hashlib
import json
import re
import sys
import urllib.parse

SECRET_FIELDS = (
    "password", "passwd", "pwd", "pass", "secret", "token",
    "api_key", "apikey", "client_secret", "authenticity_token",
)
# Values a redaction leaves behind, or that carry nothing. graftpunk writes
# ``***REDACTED***``; an earlier version of this list held "REDACTED" and "***"
# separately and so read that marker as a live secret.
INERT_WORDS = {"", "redacted", "null", "none", "undefined", "xxx"}
# A marker is the word with any run of *, [, ], <, >, - or _ around it.
INERT_SHAPE = re.compile(r"^[\*\[\]<>_-]*(redacted|null|none|undefined)[\*\[\]<>_-]*$", re.I)


def is_inert(value):
    stripped = value.strip()
    if stripped.lower() in INERT_WORDS or INERT_SHAPE.match(stripped):
        return True
    # A value that is only padding (***, xxxx) carries nothing either.
    return bool(stripped) and set(stripped) <= set("*xX-_. ")


def fingerprint(value):
    return hashlib.sha256(value.encode("utf-8", "replace")).hexdigest()[:8]


def fields_of(post):
    """(name, value) pairs from a HAR postData, params or text."""
    out = []
    for param in post.get("params") or ():
        out.append((param.get("name", ""), param.get("value", "") or ""))
    if out:
        return out
    text = post.get("text") or ""
    mime = (post.get("mimeType") or "").lower()
    if "json" in mime:
        try:
            loaded = json.loads(text)
        except (ValueError, TypeError):
            return out
        if isinstance(loaded, dict):
            return [(k, v if isinstance(v, str) else json.dumps(v)) for k, v in loaded.items()]
        return out
    if "form-urlencoded" in mime or "=" in text:
        for name, values in urllib.parse.parse_qs(text, keep_blank_values=True).items():
            out.append((name, values[0] if values else ""))
    return out


def scan(path):
    try:
        with open(path, encoding="utf-8", errors="replace") as handle:
            har = json.load(handle)
    except (OSError, ValueError) as exc:
        print(f"UNREADABLE {path}: {exc}")
        return 0
    hits = 0
    for index, entry in enumerate(har.get("log", {}).get("entries", ())):
        request = entry.get("request", {})
        post = request.get("postData") or {}
        if not post:
            continue
        for name, value in fields_of(post):
            lowered = name.lower()
            if not any(field in lowered for field in SECRET_FIELDS):
                continue
            stripped = (value or "").strip()
            state = "INERT" if is_inert(stripped) else "LIVE"
            if state == "LIVE":
                hits += 1
            print(
                f"{state:5}  {path}  entry[{index}]  "
                f"{request.get('method', '?')} {request.get('url', '?')[:90]}  "
                f"field={name!r} len={len(stripped)} sha256={fingerprint(stripped)}"
            )
    return hits


total = 0
for argument in sys.argv[1:]:
    total += scan(argument)
print(f"\nLIVE credential-bearing request bodies: {total}")
