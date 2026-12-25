# Does an observe capture hold a credential?

Written 2026-12-21 while sweeping every `gp --observe` run on one workstation.
It found four distinct plaintext passwords in HARs (atomprints, cutanddry,
texasfile) and overwrote them. Kept because the question recurs after every
observe run, and because the first version of the scanner got it wrong in a way
worth not repeating.

- `scan_har.py` — reads each HAR's `postData` (params, urlencoded, top-level
  JSON) and reports credential-shaped fields as LIVE or INERT. Prints field
  name, value length and a sha256 prefix. **Never a value.**
- `scan_nested.py` — second pass, walking request bodies at ANY depth. The
  top-level-only version missed `{"user":{"password":…}}` and
  `variables.password`, which doubled the finding from two to four. Run both.
- `radius2.py` — reads the secrets in process and reports which capture files
  contain those bytes, so a redaction can be checked for completeness.
- `redact_captures.py` — overwrites found secrets with `***REDACTED***`.
  Writes to a `.redact-tmp`, re-parses the result as JSON, then `os.replace`s,
  so a damaged file is never left in place.

**The marker is `***REDACTED***`, and an inert check that does not know that
will report graftpunk's own scrub as a live secret.** `scan_har.py`'s
`INERT_SHAPE` exists for exactly that: an earlier version held `"REDACTED"` and
`"***"` separately and matched neither.

Reporting a credential by its sha256 prefix and length, never its value, is the
point. Do not "improve" these to print values for easier debugging.
