"""Blast radius for every plaintext password the two passes found.

Reads each value in-process and reports which capture files contain those
bytes. Prints file names and a sha256 prefix only -- never a value.
"""
import hashlib, json, os, sys, urllib.parse

ROOT = sys.argv[1]
# (file, entry index, dotted path into the request body)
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


secrets = {}
for relative, index, wanted in TARGETS:
    value = value_at(os.path.join(ROOT, relative), index, wanted)
    label = hashlib.sha256(value.encode()).hexdigest()[:8] if value else "NOT-FOUND"
    print(f"{label}  len={len(value):3}  {relative}  path={wanted}")
    if value:
        secrets.setdefault(value, []).append(relative)

print(f"\ndistinct plaintext passwords: {len(secrets)}")
print("\n-- which files hold each --")
for value, origins in secrets.items():
    encoded = value.encode()
    hits = []
    for directory, _subdirs, names in os.walk(ROOT):
        for name in names:
            if name.endswith(".png"):
                continue
            full = os.path.join(directory, name)
            try:
                with open(full, "rb") as handle:
                    if encoded in handle.read():
                        hits.append(os.path.relpath(full, ROOT))
            except OSError:
                continue
    print(f"\n{hashlib.sha256(encoded).hexdigest()[:8]} (found via {origins[0]}) -> {len(hits)} file(s)")
    for hit in sorted(hits):
        print(f"  {hit}")
