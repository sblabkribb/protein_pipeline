from __future__ import annotations

from dataclasses import dataclass
import re


_HEADER_ID_RE = re.compile(r"^(\S+)")


@dataclass(frozen=True)
class FastaRecord:
    header: str
    sequence: str

    @property
    def id(self) -> str:
        h = self.header.strip()
        if not h:
            return "seq"

        # UniProt standard format: ">db|accession|name ..." where db ∈ {sp, tr}.
        # The first pipe-segment alone ("sp" or "tr") is not unique across entries,
        # so use db_accession to keep IDs distinct.
        pipe_parts = h.split("|")
        first_pipe = pipe_parts[0].strip().lower()
        if first_pipe in ("sp", "tr") and len(pipe_parts) >= 2:
            accession = pipe_parts[1].split()[0].strip()
            if accession:
                return f"{first_pipe}_{accession}"

        # Take everything before the first pipe
        base = h.split("|", 1)[0].strip()

        # Split into first word and rest
        parts = base.split(None, 1)
        first = parts[0]

        # If the first word contains '=' and the base contains 'sample=',
        # it's likely a ProteinMPNN-style parameter list header without a leading ID.
        # We keep the spaces in the base part to ensure uniqueness.
        if "=" in first and "sample=" in base:
            return base

        # Otherwise, follow standard: stop at first space
        return first


def parse_fasta(text: str) -> list[FastaRecord]:
    records: list[FastaRecord] = []
    header: str | None = None
    seq_parts: list[str] = []

    def flush() -> None:
        nonlocal header, seq_parts
        if header is None:
            return
        seq = "".join(seq_parts).replace(" ", "").replace("\t", "").strip()
        if not seq:
            raise ValueError(f"Empty FASTA sequence for header: {header!r}")
        records.append(FastaRecord(header=header, sequence=seq))
        header = None
        seq_parts = []

    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        if line.startswith(">"):
            flush()
            header = line[1:].strip()
            continue
        if header is None:
            raise ValueError("Invalid FASTA: sequence line before header")
        seq_parts.append(line)
    flush()

    if not records:
        raise ValueError("No FASTA records found")
    return records


def to_fasta(records: list[FastaRecord]) -> str:
    lines: list[str] = []
    for rec in records:
        header = rec.header.replace("\n", " ").strip()
        seq = rec.sequence.replace("\n", "").strip()
        lines.append(f">{header}")
        lines.append(seq)
    return "\n".join(lines) + "\n"



DEFAULT_PASTED_HEADER = "sequence"


def normalise_fasta_text(text: str, *, header: str = DEFAULT_PASTED_HEADER) -> str:
    """Give a pasted bare sequence the header that ``parse_fasta`` insists on.

    The web UI puts a header-less sequence into the target box on BOTH paths:
    pasting (frontend/guided.js:320 only trims) and choosing a file
    (frontend/guided.js:317 writes the header-stripped sequence). ``parse_fasta``
    then raises "Invalid FASTA: sequence line before header", so the very input the
    textarea's own placeholder asks for could not be run.

    Normalising here, at the request boundary, keeps ``parse_fasta`` strict for
    everything that really is a FASTA file. Text that already starts with '>' is
    returned untouched, so a real FASTA is never rewritten.
    """
    raw = str(text or "")
    if not raw.strip():
        return raw
    if raw.lstrip().startswith(">"):
        return raw
    if any(line.lstrip().startswith(">") for line in raw.splitlines()):
        # A '>' further down means this IS meant to be FASTA and only the first
        # header is missing. Joining it into one sequence would silently glue the
        # records together; let parse_fasta refuse it instead.
        return raw
    sequence = "".join(raw.split())
    if not sequence:
        return raw
    return f">{header}\n{sequence}\n"
