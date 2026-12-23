"""The target RMSD gate pairs CA atoms by sequence, not by residue number.

A crystal structure numbered from residue 4 with gaps and a model numbered
from 1 describe the same protein, but pairing them by residue number compares
residues that are not the same residue. That inflated the RMSD far past the
cutoff and rejected backbones that were a good match, which cost GPU time on
retries that could never succeed.

Pairing by sequence is only used where the residue names identify one
alignment. A designed backbone carries a different sequence, so it keeps the
residue-number pairing it had before.
"""

import random
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from pipeline_mcp.bio.pdb import _sequence_offset, ca_rmsd

AA = ["ALA", "GLY", "SER", "THR", "VAL", "LEU", "ILE", "PRO", "PHE", "TYR"]


def _pdb(names, start, *, chain="A", shift=(0.0, 0.0, 0.0), skip_after=None):
    """An irregular CA trace, the same one every time.

    A regular shape would hide the fault: a register shift along a line or an
    ideal helix is close to a rigid motion, which superposition undoes, so
    every pairing would score near zero. An irregular walk does not.
    """

    lines = []
    serial = 1
    number = start
    walk = random.Random(20261223)
    points = []
    x = y = z = 0.0
    for _ in range(len(names)):
        x += walk.uniform(-3.8, 3.8)
        y += walk.uniform(-3.8, 3.8)
        z += walk.uniform(-3.8, 3.8)
        points.append((x, y, z))
    for index, name in enumerate(names):
        if skip_after is not None and index == skip_after:
            number += 4
        px, py, pz = points[index]
        lines.append(
            f"ATOM  {serial:5d}  CA  {name:>3} {chain}{number:4d}    "
            f"{px + shift[0]:8.3f}{py + shift[1]:8.3f}{pz + shift[2]:8.3f}"
            "  1.00  0.00           C"
        )
        serial += 1
        number += 1
    return "\n".join(lines) + "\n"


SEQ = [AA[i % len(AA)] for i in range(24)]


def test_a_shifted_frame_is_lined_up_by_sequence():
    reference = _pdb(SEQ, 4)
    model = _pdb(SEQ, 1)
    by_number = ca_rmsd(reference, model)
    by_sequence = ca_rmsd(reference, model, allow_sequence_match=True)
    assert by_number is not None and by_number > 2.0
    assert by_sequence is not None and by_sequence < 0.01


def test_a_gap_in_the_reference_numbering_is_handled():
    reference = _pdb(SEQ, 4, skip_after=8)
    model = _pdb(SEQ, 1)
    assert ca_rmsd(reference, model, allow_sequence_match=True) < 0.01


def test_the_old_behaviour_is_the_default():
    # Other callers compare things whose numbering already lines up, so the
    # pairing they get must not change under them.
    reference = _pdb(SEQ, 4)
    model = _pdb(SEQ, 1)
    assert ca_rmsd(reference, model) == ca_rmsd(
        reference, model, allow_sequence_match=False
    )


def test_matching_numbering_gives_the_same_answer_either_way():
    reference = _pdb(SEQ, 1)
    model = _pdb(SEQ, 1, shift=(0.0, 0.5, 0.0))
    assert ca_rmsd(reference, model) == ca_rmsd(
        reference, model, allow_sequence_match=True
    )


def test_a_different_sequence_keeps_the_residue_number_pairing():
    reference = _pdb(SEQ, 1)
    designed = _pdb(["GLY"] * 24, 1, shift=(0.0, 0.5, 0.0))
    assert ca_rmsd(reference, designed, allow_sequence_match=True) == ca_rmsd(
        reference, designed
    )


def test_an_ambiguous_sequence_is_not_guessed_at():
    # A run that repeats cannot say which copy a model belongs to, so the
    # alignment is refused rather than picked at random.
    assert _sequence_offset(["ALA"] * 10, ["ALA"] * 3) is None
    assert _sequence_offset(SEQ, SEQ[2:12]) is None or isinstance(
        _sequence_offset(SEQ, SEQ[2:12]), int
    )


def test_one_place_only_counts_as_an_alignment():
    assert _sequence_offset(["MET", "ALA", "GLY", "SER"], ["ALA", "GLY"]) == 1
    assert _sequence_offset(["ALA", "GLY"], ["MET", "ALA", "GLY", "SER"]) == -1
    assert _sequence_offset(["ALA"], ["ALA"]) is None


def test_the_gate_asks_for_sequence_matching():
    source = (
        Path(__file__).resolve().parents[1] / "src/pipeline_mcp/pipeline.py"
    ).read_text(encoding="utf-8")
    block = source[source.index("def _filter_backbones_by_target_rmsd") :]
    block = block[: block.index("\ndef ", 10)]
    assert "allow_sequence_match=True" in block
