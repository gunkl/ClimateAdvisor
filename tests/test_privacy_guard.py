"""Privacy guard: personal identifiers removed from the repository must not come back.

The forbidden values are kept here as SHA-256 digests, so this file does not write them in plain
text. That is only a convenience: digests of short words can be brute-forced, so this is not a
secret store.

Two passes run over every tracked file (and every tracked file name):

* Word sequences. Each line is percent-decoded, accent-stripped (NFKD), split at CamelCase, lower-cased
  and cut into runs of letters. Windows of 1 to 3 consecutive words are hashed twice, joined with ``_``
  and joined with nothing. This catches ``a_b``, ``A B``, ``a/b``, ``a.b``, ``a-b``, ``AB``, ``Ab``,
  ``ab`` and ``a%20b``. It does not catch other encodings (base64, escapes, reversed text) or
  a sequence broken across lines.
* Coordinate pairs. Decimal numbers with 2 to 6 decimals and their sign are hashed; a file is flagged
  only when it holds both the latitude form and the longitude form of a forbidden pair, so an ordinary
  number such as ``took 120.43 s`` or ``v1.120.43`` never matches.

A failure prints ``path:line`` only, never the match. To forbid another value, add the digest of its
normalised form (and the CRC32 of its first word) to the tables below.
"""

from __future__ import annotations

import hashlib
import re
import subprocess
import unicodedata
import zlib
from pathlib import Path
from urllib.parse import unquote

import pytest

ROOT = Path(__file__).resolve().parent.parent
_MAX_BYTES = 8_000_000
_MAX_WORDS = 3
_WORD = re.compile(r"[a-z]+")
_CAMEL = re.compile(r"(?<=[a-z0-9])(?=[A-Z])")
_NUMBER = re.compile(r"(?<![\d.])-?\d{1,3}\.\d{2,6}(?!\d)")
_PERCENT = re.compile(r"%[0-9A-Fa-f]{2}")

# Word-sequence tables (digest of the "_"-joined and of the run-together form; CRC32 of the first word
# and of the run-together form, used only to skip most windows quickly).
_WORDS_SHA256 = frozenset(
    {
        "019fc34a361b7237613ea6b59669379602c0657b59f2dd59ecdfeb13c444349f",
        "55a53bb633ce1c28c8af7225470cf3bf649306bfa307d0753779b4b43b95f893",
        "72be22ca0ab0d74dbfc2eca83d405c4adf74972c3754dc0af52e87ded069a73a",
        "91f89424d0d9146ceeea28825df0be2bf9412f939358c1ae1380504ec1ab87a4",
        "a0a52151128c290edfc1bbce67d55354798b1f44f65f25e9dd91a36fa1d29f49",
        "f685d159473fb89564f7dbd65e81608a6346f5d7daed0d901e05ae931f0ad767",
    }
)
_WORDS_CRC32 = frozenset({344172009, 356182446, 1909853392, 2428848064, 3362125426, 4220851823})

# Coordinate pairs: (digests of the accepted latitude forms, digests of the accepted longitude forms).
_COORD_PAIRS = (
    (
        frozenset({"c072555028ad44ba848feb08c0a2c6eabcaef462f811b865cb691be03b6a2a27"}),
        frozenset({"d09d6d9810cff5b5225b7329641d78de3d4c7edd36d4db282156fb5b05d7fa0e"}),
    ),
    (
        frozenset(
            {
                "b4d60f0b74e24ad4cb3259ce2eb2dec66ebd3e2606c6b902411dacd96683e6d6",
                "20e1c3084a39e58bc6db77f2af88c4382fd1b2bd687f309a06e8d492f4aa2636",
                "c5232d0aa22d9931737b650d1ad952daf5437a154e3abf6f87ed609b7eb20b31",
                "05f92a2713e288ecb8af651a33a62074559bedfdd282d87357bbecc63a1d403b",
            }
        ),
        frozenset(
            {
                "2f78489b581296ac6f3c958a2096981aa663cba0e2d186860ed08b39c729d3e7",
                "ae4bd630b56b66e89dd82b5d65017a0d909a7af79f5feb05ae6d38aa4109c6f1",
                "397cac04d2769fc8b24a3a08a4c9c1966bcc99bf9ad3b770870a64a9271e08a7",
                "cca0a3ef6f216b7900cac273cf4d293085a0d6d2f5ea2eb193448db143c85fc7",
            }
        ),
    ),
)


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def make_tables(phrases, coord_pairs=()):
    """Build (words_sha, words_crc, coord_pairs) from plain phrases; used by the self-test only."""
    sha, crc = set(), set()
    for phrase in phrases:
        words = phrase.split()
        sha.add(_sha("_".join(words)))
        sha.add(_sha("".join(words)))
        crc.add(zlib.crc32(words[0].encode()))
        crc.add(zlib.crc32("".join(words).encode()))
    pairs = tuple((frozenset(_sha(a) for a in lat), frozenset(_sha(b) for b in lon)) for lat, lon in coord_pairs)
    return frozenset(sha), frozenset(crc), pairs


def _normalise(line: str) -> str:
    if "%" in line and _PERCENT.search(line):
        line = unquote(line)
    if not line.isascii():
        line = "".join(c for c in unicodedata.normalize("NFKD", line) if not unicodedata.combining(c))
    return line


def _line_has_words(line: str, sha: frozenset, crc: frozenset) -> bool:
    text = _CAMEL.sub(" ", _normalise(line)).lower()
    words = _WORD.findall(text)
    for i, first in enumerate(words):
        for n in range(1, _MAX_WORDS + 1):
            chunk = words[i : i + n]
            if len(chunk) < n:
                break
            if zlib.crc32(first.encode()) not in crc and zlib.crc32("".join(chunk).encode()) not in crc:
                continue
            if _sha("_".join(chunk)) in sha or _sha("".join(chunk)) in sha:
                return True
    return False


def scan_text(text: str, tables=None) -> list[int]:
    """Line numbers (1-based) of forbidden content in ``text``."""
    sha, crc, pairs = tables or (_WORDS_SHA256, _WORDS_CRC32, _COORD_PAIRS)
    hits = []
    pair_lat = [None] * len(pairs)
    pair_lon = [None] * len(pairs)
    for lineno, line in enumerate(text.splitlines(), 1):
        if _line_has_words(line, sha, crc):
            hits.append(lineno)
        if pairs and "." in line:
            for number in _NUMBER.findall(line):
                digest = _sha(number)
                for k, (lats, lons) in enumerate(pairs):
                    if digest in lats and pair_lat[k] is None:
                        pair_lat[k] = lineno
                    if digest in lons and pair_lon[k] is None:
                        pair_lon[k] = lineno
    for lat, lon in zip(pair_lat, pair_lon, strict=True):
        if lat is not None and lon is not None:
            hits.append(max(lat, lon))
    return sorted(set(hits))


def _tracked_files() -> list[Path]:
    try:
        out = subprocess.run(["git", "ls-files", "-z"], cwd=ROOT, capture_output=True, check=True).stdout
    except (OSError, subprocess.CalledProcessError) as exc:
        pytest.skip(f"git ls-files unavailable ({type(exc).__name__}); the guard needs a git checkout")
    return [ROOT / p for p in out.decode("utf-8", "replace").split("\0") if p]


_PROBE = make_tables(["probe word"], [(["12.34"], ["-56.78"])])


@pytest.mark.parametrize(
    "text",
    [
        "probe_word",
        "Probe Word",
        "x/probe/word/y",
        "PROBE.WORD",
        "probe-word",
        "ProbeWord",
        "probeword",
        "a probe%20word b",
        "PROBEWORD",
        "pröbe wörd",
    ],
)
def test_scanner_flags_every_supported_spelling(text):
    assert scan_text(text, _PROBE) == [1]


@pytest.mark.parametrize("text", ["probe and word", "probes word", "problem"])
def test_scanner_ignores_unrelated_words(text):
    assert scan_text(text, _PROBE) == []


def test_scanner_coordinate_pair_needs_both_and_ignores_ordinary_numbers():
    assert scan_text("lat 12.34\nlon -56.78", _PROBE) == [2]
    assert scan_text('{"a": 12.340, "b": -56.78, "c": 12.34}', _PROBE) == [1]
    for ordinary in (
        "[100, 120, 43]",
        "v1.120.43",
        "took 120.43 s",
        "lat 12.34 only",
        "-56.78 only",
        "56.78 and 12.34",
    ):
        assert scan_text(ordinary, _PROBE) == [], ordinary


def test_no_forbidden_personal_value_in_tracked_files():
    hits = []
    for path in _tracked_files():
        rel = path.relative_to(ROOT).as_posix()
        if scan_text(rel):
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
        hits.extend(f"{rel}:{n}" for n in scan_text(data.decode("utf-8", "ignore")))
    assert not hits, "a removed personal identifier reappeared at: " + ", ".join(hits)
