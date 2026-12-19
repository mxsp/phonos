"""Reading sequence files the way people really save them.

Tester feedback 2026-12-19: a FASTA file chosen as the input of ColabFold or Boltz-2 had its record name (the ``>`` line)
read as part of the sequence, while the same text typed into the box worked. Files differ from typed text in how they
are encoded and how their lines end:

* a UTF-8 byte-order mark (Windows editors) sits in front of the ``>``: Python's ``str.strip()`` does not remove it, so
  the header line no longer starts with ``>`` and every letter of it became a residue;
* UTF-16 files (PowerShell redirects, Notepad "Unicode") are not UTF-8 at all and were decoded as Latin-1 garbage;
* old Mac files end lines with a bare ``\\r``, so the whole file looked like one header line.

``decode_text`` and ``normalise_text`` fix the bytes and the text; ``fasta_records`` and ``first_record`` read the records.
"""
from typing import List, Tuple

# Characters that are invisible in an editor but are not whitespace for Python.
_INVISIBLE = dict.fromkeys(map(ord, "\ufeff\u200b\u200c\u200d\u2060"))


def decode_text(raw: bytes) -> Tuple[str, str]:
    """Decode a file's bytes: UTF-8 (with or without BOM), UTF-16/32 with BOM, else Latin-1. Returns ``(text, encoding)``."""
    if raw.startswith((b"\xff\xfe\x00\x00", b"\x00\x00\xfe\xff")):
        return raw.decode("utf-32"), "utf-32"
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        return raw.decode("utf-16", errors="replace"), "utf-16"
    # UTF-16 without a BOM: ASCII text has a NUL in every second byte.
    if len(raw) >= 4 and raw[1:2] == b"\x00" and raw[3:4] == b"\x00" and raw[0:1] != b"\x00":
        return raw.decode("utf-16-le", errors="replace"), "utf-16-le"
    if len(raw) >= 4 and raw[0:1] == b"\x00" and raw[2:3] == b"\x00" and raw[1:2] != b"\x00":
        return raw.decode("utf-16-be", errors="replace"), "utf-16-be"
    try:
        text = raw.decode("utf-8-sig")
        return text, "utf-8-sig" if raw.startswith(b"\xef\xbb\xbf") else "utf-8"
    except UnicodeDecodeError:
        return raw.decode("latin-1"), "latin-1"


def normalise_text(text: str) -> str:
    """Remove BOM / zero-width characters and make every line end ``\\n``."""
    text = str(text or "").replace("\r\n", "\n").replace("\r", "\n")
    return text.translate(_INVISIBLE).replace("\xa0", " ")


def fasta_records(text: str) -> List[Tuple[str, str]]:
    """``[(header, residues), ...]`` of FASTA text; text with no ``>`` line is one record with an empty header.

    Residues are the record's lines joined without any whitespace. Nothing else is dropped: a wrong character stays in
    the sequence so that the alphabet check of the model names it, instead of the job running on a changed sequence.
    """
    records: List[Tuple[str, List[str]]] = []
    for line in normalise_text(text).split("\n"):
        line = line.strip()
        if not line or line.startswith(";"):
            continue
        if line.startswith(">"):
            records.append((line[1:].strip(), []))
        else:
            if not records:
                records.append(("", []))
            records[-1][1].append("".join(line.split()))
    return [(head, "".join(parts)) for head, parts in records if "".join(parts)]


def first_record(text: str) -> str:
    """Residues of the first FASTA record (the only one a single-sequence model can take)."""
    records = fasta_records(text)
    return records[0][1] if records else ""
