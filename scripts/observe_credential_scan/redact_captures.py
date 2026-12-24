"""Overwrite plaintext passwords in graftpunk observe captures.

Reads each secret out of the entry that holds it, then replaces those bytes
with graftpunk's own marker everywhere under the observe tree. Writes to a
temp file, re-parses it as JSON, and only then renames over the original, so
a file is never left damaged. Prints counts and sha256 prefixes, never a value.

Usage: redact_captures.py OBSERVE_ROOT [--apply]
"""
import hashlib, json, os, re, sys, urllib.parse

MARKER = "***REDACTED***"
ROOT = sys.argv[1]
APPLY = "--apply" in sys.argv[2:]

TARGETS = [
    ("atomprints/20260825-212821-65009/network.har", 107, "password"),
    ("atomprints/20260825-212821-65009/network.sanitized.har", 388,
     "specs.Join_Neu_Controller[1].state.password"),
    ("cutanddry/20261103-194944-92529/network.har", 87, "variables.password"),
    ("texasfile/20261016-162245-83337/network.har", 204, "password"),
]


def walk(node, path=""):
    if isinstance(node, dict):
        for key, value in node.items():
            yield from walk(value, f"{path}.{key}" if path else str(key))
    elif isinstance(node, list):
        for index, value in enumerate(node):
            yield from walk(value, f"{path}[{index}]")
    elif isinstance(node, str):
        yield path, node


def value_at(path, index, wanted):
    with open(path, encoding="utf-8", errors="replace") as handle:
        har = json.load(handle)
    post = har["log"]["entries"][index]["request"].get("postData", {})
    for param in post.get("params") or ():
        if param.get("name") == wanted:
            return param.get("value") or ""
    text = post.get("text") or ""
    if text.lstrip()[:1] in "{[":
        try:
            for found, value in walk(json.loads(text)):
                if found == wanted:
                    return value
        except (ValueError, TypeError):
            pass
    for name, values in urllib.parse.parse_qs(text, keep_blank_values=True).items():
        if name == wanted and values:
            return values[0]
    return ""


secrets = set()
print("== secrets to overwrite ==")
for relative, index, wanted in TARGETS:
    value = value_at(os.path.join(ROOT, relative), index, wanted)
    if not value:
        print(f"  NOT FOUND in {relative} at {wanted} -- already redacted?")
        continue
    if MARKER in value or not value.strip():
        print(f"  already a marker: {relative}")
        continue
    secrets.add(value)
    print(f"  {hashlib.sha256(value.encode()).hexdigest()[:8]}  len={len(value)}  {relative}")

if not secrets:
    print("\nnothing to do")
    raise SystemExit(0)

print(f"\n== {'APPLYING' if APPLY else 'DRY RUN'} across {ROOT} ==")
changed = 0
for directory, _subdirs, names in os.walk(ROOT):
    for name in names:
        if name.endswith(".png"):
            continue
        full = os.path.join(directory, name)
        try:
            with open(full, "rb") as handle:
                raw = handle.read()
        except OSError:
            continue
        new = raw
        hits = 0
        for secret in secrets:
            encoded = secret.encode()
            count = new.count(encoded)
            if count:
                hits += count
                new = new.replace(encoded, MARKER.encode())
        if not hits:
            continue
        shown = os.path.relpath(full, ROOT)
        if not APPLY:
            print(f"  would replace {hits:3} occurrence(s) in {shown}")
            changed += 1
            continue
        # Only a .har or .json must still parse; other files are free text.
        if name.endswith((".har", ".json")):
            try:
                json.loads(new.decode("utf-8", "replace"))
            except ValueError as exc:
                print(f"  REFUSED {shown}: would not parse as JSON ({exc}); left untouched")
                continue
        temp = full + ".redact-tmp"
        with open(temp, "wb") as handle:
            handle.write(new)
        os.chmod(temp, os.stat(full).st_mode & 0o7777)
        os.replace(temp, full)
        print(f"  replaced {hits:3} occurrence(s) in {shown}")
        changed += 1
print(f"\nfiles {'that would change' if not APPLY else 'changed'}: {changed}")
