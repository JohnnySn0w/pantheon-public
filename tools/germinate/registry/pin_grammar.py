"""The pin-line grammar shared by ``repin`` and the pin-merge verifier (T-6837 U1).

``repin`` rewrites five kinds of pin line in place. The pin-merge verifier masks the same
lines, so both must read ONE grammar: a second copy would let the two disagree about what a
pin line is. The regexes below were moved here verbatim from ``repin.py``; ``repin`` binds
them back under its old private names, so its behaviour is byte-identical.

``SENTINEL`` is what the verifier writes over a pin VALUE token: a well-formed
``sha256:<64 hex>`` (the hash of a fixed label), so a masked file still parses and still
passes ``schema.DIGEST_RE``. Nothing here touches the file system or git.
"""

from __future__ import annotations

import hashlib
import re

from tools.germinate.registry import schema as S

FIELD_LINE = r"^(?P<indent>[ ]+){name}:[ ]*(?P<value>\S+)[ ]*$"
REF_LINE = re.compile(r"^(?P<indent>[ ]*)invariant_list_ref:(?P<rest>[^\n]*)$", flags=re.MULTILINE)
# What may follow the key: optional matching quotes round the value, then an optional `  # comment`.
REF_REST = re.compile(r"^[ ]*(?P<q>['\"]?)(?P<value>[^\s'\"#]+)(?P=q)(?:[ ]+#.*)?[ ]*$")

# The contract fields repin recomputes by `<name>:` line; the refs are scanned by REF_LINE.
CONTRACT_FIELDS = ("contract_digest", "handlers_digest", "planner_digest", "invariant_list_digest")

SENTINEL = "sha256:" + hashlib.sha256(b"T-6837 pin-merge mask sentinel v1").hexdigest()


def registry_digest_pattern(module: str, old: str) -> re.Pattern[str]:
    """The registry row's ``module:`` + ``digest:`` lines, capturing everything before the old digest."""

    return re.compile(
        r"(module:[ ]*" + re.escape(module) + r"[ ]*\n[ ]+digest:[ ]*)" + re.escape(old) + r"(?=[ ]*$)",
        flags=re.MULTILINE,
    )


def _splice(text: str, spans: list[tuple[int, int]]) -> str:
    """Replace each (lo, hi) span with SENTINEL (spans are disjoint; applied last-to-first)."""

    for lo, hi in sorted(spans, reverse=True):
        text = text[:lo] + SENTINEL + text[hi:]
    return text


def mask_contract(text: str) -> str:
    """A contract module with every pin VALUE token replaced by SENTINEL.

    Masked: the value of each ``contract_digest`` / ``handlers_digest`` / ``planner_digest`` /
    ``invariant_list_digest``
    line when it is a bare ``sha256:<64 hex>`` token (a quoted or odd value stays content), and the tail after the ``@`` of each ``invariant_list_ref`` line (the
    list-id prefix, quotes and comment are content, not pin). A line outside the grammar is left
    alone, so it stays plain content that must merge byte-exact.
    """

    for name in CONTRACT_FIELDS:
        found = re.finditer(FIELD_LINE.format(name=re.escape(name)), text, flags=re.MULTILINE)
        text = _splice(text, [m.span("value") for m in found if S.DIGEST_RE.match(m.group("value"))])
    spans: list[tuple[int, int]] = []
    for line in REF_LINE.finditer(text):
        rest = REF_REST.match(line.group("rest"))
        if rest is None:
            continue
        head, at, tail = rest.group("value").rpartition("@")
        if at and S.DIGEST_RE.match(tail):
            base = line.start("rest")
            spans.append((base + rest.end("value") - len(tail), base + rest.end("value")))
    return _splice(text, spans)


def mask_registry(text: str, rows: list[tuple[str, str]]) -> str:
    """The registry with the ``digest:`` of each pinned internal row ``(module, digest)`` masked.

    Each row's ``module:`` + ``digest:`` pair must be found exactly once (the repin rule).
    """

    spans: list[tuple[int, int]] = []
    for module, old in rows:
        hits = list(registry_digest_pattern(module, old).finditer(text))
        if len(hits) != 1:
            raise ValueError(f"cannot locate {module}'s `module:` + `digest:` lines uniquely")
        spans.append((hits[0].end(1), hits[0].end(1) + len(old)))
    return _splice(text, spans)
