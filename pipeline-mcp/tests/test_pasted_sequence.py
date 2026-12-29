"""A sequence pasted into the target box has to be runnable.

The guided page puts a header-less sequence into #targetFasta on both paths —
pasting (frontend/guided.js:320 only trims) and choosing a file
(frontend/guided.js:317 writes the header-stripped sequence) — and the strict
parse_fasta used by the pipeline rejects text with no '>' line. These tests pin
the normalisation that makes that input work, and pin that a real FASTA is not
rewritten.
"""

import pytest

from pipeline_mcp.bio.fasta import normalise_fasta_text, parse_fasta
from pipeline_mcp.router import request_from_prompt
from pipeline_mcp.tools import pipeline_request_from_args


BARE = "MKTAYIAKQRQISFVKSHFSRQ"


def test_a_bare_pasted_sequence_now_parses():
    request = pipeline_request_from_args({"target_fasta": BARE})
    records = parse_fasta(request.target_fasta)
    assert len(records) == 1
    assert records[0].sequence == BARE


def test_without_the_fix_the_strict_parser_still_refuses_a_bare_sequence():
    # parse_fasta itself must stay strict; only the request boundary is lenient.
    with pytest.raises(ValueError, match="sequence line before header"):
        parse_fasta(BARE)


def test_a_real_fasta_is_left_exactly_as_it_was():
    original = f">sp|P001|TARGET a real header\n{BARE}\n"
    assert normalise_fasta_text(original) == original
    request = pipeline_request_from_args({"target_fasta": original})
    assert request.target_fasta == original
    assert parse_fasta(request.target_fasta)[0].header.startswith("sp|P001|TARGET")


def test_leading_blank_lines_before_a_header_do_not_trigger_normalisation():
    original = f"\n\n  >target\n{BARE}\n"
    assert normalise_fasta_text(original) == original


@pytest.mark.parametrize(
    "pasted",
    [
        BARE,
        f"  {BARE}  ",
        f"{BARE[:10]}\r\n{BARE[10:]}\r\n",
        f"{BARE[:10]} {BARE[10:]}",
        BARE.lower(),
        "MKTAYIAK/QRQISFVKSHFSRQ",
    ],
)
def test_the_shapes_people_actually_paste_all_become_one_record(pasted):
    request = pipeline_request_from_args({"target_fasta": pasted})
    records = parse_fasta(request.target_fasta)
    assert len(records) == 1
    assert records[0].sequence == "".join(pasted.split())


def test_a_multi_record_paste_keeps_both_records():
    pasted = f">a\n{BARE}\n>b\nMGSSHHHHHHSSGLVPRGSHM\n"
    request = pipeline_request_from_args({"target_fasta": pasted})
    assert [r.header for r in parse_fasta(request.target_fasta)] == ["a", "b"]


def test_an_empty_target_is_untouched_and_still_refused():
    assert normalise_fasta_text("") == ""
    assert normalise_fasta_text("   ") == "   "
    with pytest.raises(ValueError, match="required"):
        pipeline_request_from_args({"target_fasta": "   "})


def test_the_prompt_route_normalises_too():
    request = request_from_prompt(prompt="fold this target", target_fasta=BARE, target_pdb="")
    assert parse_fasta(request.target_fasta)[0].sequence == BARE


def test_a_fasta_whose_first_header_is_missing_is_refused_not_glued_together():
    # "MKTA...\n>b\nMGSS..." is a damaged FASTA, not a bare sequence. Joining it
    # would silently splice the two records into one; it must still be refused.
    damaged = f"{BARE}\n>b\nMGSSHHHHHHSSGLVPRGSHM\n"
    assert normalise_fasta_text(damaged) == damaged
    request = pipeline_request_from_args({"target_fasta": damaged})
    with pytest.raises(ValueError, match="sequence line before header"):
        parse_fasta(request.target_fasta)


def test_the_normalised_record_carries_the_documented_header():
    request = pipeline_request_from_args({"target_fasta": BARE})
    assert parse_fasta(request.target_fasta)[0].header == "sequence"
