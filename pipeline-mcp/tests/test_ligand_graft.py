"""Carrying a ligand from the structure it came from into a predicted model."""

import math

from pipeline_mcp.bio.pdb import graft_ligand, ligand_lines, superpose_transform


def _atom(serial, name, resname, chain, resseq, xyz, record="ATOM", element=" C"):
    x, y, z = xyz
    return (
        f"{record:<6}{serial:>5}  {name:<3}{resname:>4} {chain}{resseq:>4}    "
        f"{x:8.3f}{y:8.3f}{z:8.3f}  1.00  0.00          {element:>2}"
    )


def _coords(line):
    return (
        float(line[30:38]),
        float(line[38:46]),
        float(line[46:54]),
    )


_PROTEIN = [
    (1, (0.0, 0.0, 0.0)),
    (2, (3.8, 0.0, 0.0)),
    (3, (7.6, 1.0, 0.0)),
    (4, (11.4, 1.0, 1.0)),
    (5, (15.2, 2.0, 1.0)),
]
_LIGAND = [(5.0, 5.0, 0.0), (6.0, 5.5, 0.5)]


def _holo_pdb():
    lines = [
        _atom(i, "CA", "ALA", "A", resseq, xyz) for i, (resseq, xyz) in enumerate(_PROTEIN, 1)
    ]
    lines += [
        _atom(100 + i, f"C{i}", "LDP", "B", 501, xyz, record="HETATM")
        for i, xyz in enumerate(_LIGAND, 1)
    ]
    return "\n".join(lines) + "\nEND\n"


def _rotate_z(xyz, degrees, shift):
    angle = math.radians(degrees)
    x, y, z = xyz
    return (
        x * math.cos(angle) - y * math.sin(angle) + shift[0],
        x * math.sin(angle) + y * math.cos(angle) + shift[1],
        z + shift[2],
    )


def _model_pdb(*, degrees=37.0, shift=(12.0, -4.0, 3.0), first_resseq=1):
    """The same protein somewhere else in space, and numbered from `first_resseq`."""
    lines = [
        _atom(i, "CA", "ALA", "A", first_resseq + offset, _rotate_z(xyz, degrees, shift))
        for i, (offset, (_, xyz)) in enumerate(enumerate(_PROTEIN), 1)
    ]
    return "\n".join(lines) + "\nEND\n"


def test_ligand_lands_where_the_protein_went():
    grafted = graft_ligand(_model_pdb(), _holo_pdb(), chains=["A"], ligand_resnames=["LDP"])
    assert grafted is not None
    text, chain_id, atom_count = grafted
    assert atom_count == len(_LIGAND)

    placed = [
        raw
        for raw in text.splitlines()
        if raw[:6].strip() == "HETATM" and raw[17:20].strip() == "LDP"
    ]
    assert len(placed) == len(_LIGAND)
    for raw, original in zip(placed, _LIGAND):
        assert raw[21:22] == chain_id
        expected = _rotate_z(original, 37.0, (12.0, -4.0, 3.0))
        for got, want in zip(_coords(raw), expected):
            assert abs(got - want) < 1e-2


def test_ligand_gets_a_chain_of_its_own():
    text, chain_id, _ = graft_ligand(
        _model_pdb(), _holo_pdb(), chains=["A"], ligand_resnames=["LDP"]
    )
    protein_chains = {
        raw[21:22] for raw in text.splitlines() if raw[:6].strip() == "ATOM"
    }
    assert chain_id not in protein_chains


def test_a_model_numbered_from_elsewhere_still_lines_up():
    """A prediction numbered from 1 against a crystal numbered from 8."""
    grafted = graft_ligand(
        _model_pdb(first_resseq=8), _holo_pdb(), chains=["A"], ligand_resnames=["LDP"]
    )
    assert grafted is not None
    placed = [raw for raw in grafted[0].splitlines() if raw[:6].strip() == "HETATM"]
    expected = _rotate_z(_LIGAND[0], 37.0, (12.0, -4.0, 3.0))
    for got, want in zip(_coords(placed[0]), expected):
        assert abs(got - want) < 1e-2


def test_no_ligand_means_nothing_to_graft():
    protein_only = "\n".join(
        _atom(i, "CA", "ALA", "A", resseq, xyz) for i, (resseq, xyz) in enumerate(_PROTEIN, 1)
    )
    assert graft_ligand(_model_pdb(), protein_only, chains=["A"]) is None


def test_water_is_not_a_ligand():
    holo = _holo_pdb().replace("LDP", "HOH")
    assert ligand_lines(holo) == []


def test_too_few_atoms_to_superpose():
    tiny = _atom(1, "CA", "ALA", "A", 1, (0.0, 0.0, 0.0))
    assert superpose_transform(tiny, tiny, chains=["A"]) is None
