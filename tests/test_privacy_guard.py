"""Privacy guard: real personal identifiers must not reappear in the tracked tree.

The forbidden strings are stored only as SHA-256 digests of normalised word sequences, so this file
does not itself contain what it guards against. Text is lower-cased and split into runs of letters and
digits; every run of 1 to 3 consecutive words, joined with "_", is hashed and compared. That catches an
entity id, a display name, a coordinate pair or a local path whatever the separators or case are
(``a_b``, ``A B``, ``a/b``, ``a.b``). A cheap CRC pre-filter on the first word keeps the scan fast.

To forbid another value: ``sha256("word1_word2".encode()).hexdigest()`` (and ``zlib.crc32`` of its first
word) go in the two tables below. Never write the plaintext here.
"""

from __future__ import annotations

import hashlib
import re
import subprocess
import zlib
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
_WORD = re.compile(r"[a-z0-9]+")
_MAX_BYTES = 8_000_000
_MAX_WORDS = 3

_FORBIDDEN_SHA256 = frozenset(
    {
        "72be22ca0ab0d74dbfc2eca83d405c4adf74972c3754dc0af52e87ded069a73a",
        "55a53bb633ce1c28c8af7225470cf3bf649306bfa307d0753779b4b43b95f893",
        "91f89424d0d9146ceeea28825df0be2bf9412f939358c1ae1380504ec1ab87a4",
        "9218ae021fa07d4b90e726b4032272cb285763eef9768b4ed6a49176fe2255f8",
        "6c47cf3761b9e5c65813cff80f8a744601a684fbb183f8b7b93976d09b8c85dc",
        "c3eb9ba76beed9ced615adf4f89421d72557fc128ccf3c334cd4e72d0a49ec48",
    }
)
_FIRST_WORD_CRC32 = frozenset({3362125426, 344172009, 1909853392, 289485416, 2483454842})


def find_forbidden(text: str) -> bool:
    """True when ``text`` contains any forbidden word sequence."""
    words = _WORD.findall(text.lower())
    for i, first in enumerate(words):
        if zlib.crc32(first.encode()) not in _FIRST_WORD_CRC32:
            continue
        for n in range(1, _MAX_WORDS + 1):
            chunk = words[i : i + n]
            if len(chunk) < n:
                break
            if hashlib.sha256("_".join(chunk).encode()).hexdigest() in _FORBIDDEN_SHA256:
                return True
    return False


def _tracked_files() -> list[Path]:
    out = subprocess.run(["git", "ls-files", "-z"], cwd=ROOT, capture_output=True, check=True).stdout.decode(
        "utf-8", "replace"
    )
    return [ROOT / p for p in out.split("\0") if p]


def test_scanner_flags_a_planted_forbidden_sequence_in_any_spelling():
    # Build the probe from the same hashed table's preimage-free route: a digest we can recompute.
    probe_words = ["probe", "word"]
    digest = hashlib.sha256("_".join(probe_words).encode()).hexdigest()
    crc = zlib.crc32(probe_words[0].encode())
    globals_ = globals()
    saved = (globals_["_FORBIDDEN_SHA256"], globals_["_FIRST_WORD_CRC32"])
    try:
        globals_["_FORBIDDEN_SHA256"] = frozenset({digest})
        globals_["_FIRST_WORD_CRC32"] = frozenset({crc})
        for spelling in ("probe_word", "Probe Word", "x/probe/word/y", "PROBE.WORD", "probe-word"):
            assert find_forbidden(spelling), spelling
        assert not find_forbidden("probe and word, unrelated")
    finally:
        globals_["_FORBIDDEN_SHA256"], globals_["_FIRST_WORD_CRC32"] = saved


def test_no_forbidden_personal_value_in_tracked_files():
    hits = []
    for path in _tracked_files():
        rel = path.relative_to(ROOT).as_posix()
        if find_forbidden(rel):
            hits.append(f"{rel} (file name)")
            continue
        try:
            if not path.is_file() or path.stat().st_size > _MAX_BYTES:
                continue
            data = path.read_bytes()
        except OSError:
            continue
        if b"\0" in data[:4096]:
            continue
        if find_forbidden(data.decode("utf-8", "ignore")):
            hits.append(rel)
    assert not hits, "personal identifier reappeared in: " + ", ".join(hits)
