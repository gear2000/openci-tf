# SPDX-FileCopyrightText: 2026 Config0, Inc.
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The limit on the tool output that a folder script prints, and what of it may be quoted.

The engine keeps everything a script prints in the done marker, and a marker over its size
limit is refused. The full output of each stage is in its own saved file.
"""
from __future__ import annotations

from src.domain.engine.artifact_limits import MAX_DONE_MARKER_BYTES

OUTCOME_TAG = "openci_tf_outcome"
# Everything after this line is about the uploads and not about the command that failed.
SAVING_FILES = "openci-tf: saving the run files"
OUTPUT_CUT = "openci-tf: the rest of this output is only in the saved file"
_EXPIRY_SEEN = "openci-tf: the output after this point reports an expired token"
# At most five commands of a script print tool output. They share the marker with its other fields.
MAX_STAGE_OUTPUT_JSON_BYTES = MAX_DONE_MARKER_BYTES // 8

EXPIRY_SIGNATURES = ("expiredtoken", "expired token", "security token included in the request is expired")

# Copies tool output to the done marker as whole lines, as they come, up to a limit. It stops
# at a line with the record tag. After that it prints only fixed text, and it exits 3.
OUTPUT_LIMITER = f"""
import json, os, sys
left, tag = int(sys.argv[1]), b"{OUTCOME_TAG}"
signs = {tuple(sign.encode() for sign in EXPIRY_SIGNATURES)!r}
def put(data):
    while data:
        data = data[os.write(1, data):]
line, cut, seen = b"", False, False
while True:
    chunk = os.read(0, 65536)
    line += chunk
    while not cut and line:
        end = line.find(b"\\n") + 1
        if not end and chunk and len(line) <= left:
            break
        text = line[:end or len(line)]
        left -= len(json.dumps(text.decode("utf-8", "replace"))) - 2
        if left < 0 or tag in text:
            cut = True
            put(b"\\n{OUTPUT_CUT}\\n")
        else:
            put(text if end else text + b"\\n")
            line = line[len(text):]
    if cut:
        if not seen and any(sign in line.lower() for sign in signs):
            seen = True
            put(b"{_EXPIRY_SEEN}\\n")
        line = line[-64:]
    if not chunk:
        break
sys.exit(3 if cut else 0)
""".strip()


def _expiry_line(text: str) -> str:
    return f"{_EXPIRY_SEEN}\n" if any(sign in text.lower() for sign in EXPIRY_SIGNATURES) else ""


def quotable_output(output: str) -> str:
    """Return the part of captured output that an error message may quote.

    A value is hidden everywhere when one line calls it a password. After a cut that line can
    be missing, so nothing is quoted. What is left out still says if a credential expired.
    """
    lines = output.split("\n")
    if OUTPUT_CUT in lines:
        return f"{OUTPUT_CUT}\n{_expiry_line(output)}"
    if SAVING_FILES in lines:
        last = len(lines) - lines[::-1].index(SAVING_FILES)
        return "\n".join(lines[: last - 1]) + "\n" + _expiry_line("\n".join(lines[last:]))
    return output
