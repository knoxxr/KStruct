"""Headless CLI and programmatic solver entrypoints for KStruct (no Qt/GUI required)."""

from __future__ import annotations

import json
import zipfile
from pathlib import Path
from typing import Any


def list_materials_summary(category: str | None = None) -> list[dict[str, Any]]:
    """Return available material records from KStruct's built-in standards library."""
    from importlib import resources

    raw = resources.files("kstruct.resources").joinpath("materials.json").read_text(encoding="utf-8")
    data = json.loads(raw)
    out: list[dict[str, Any]] = []
    for rec in data.get("materials", []):
        if category and rec.get("category", "") != category:
            continue
        out.append(
            {
                "id": rec["id"],
                "name": rec.get("ko") or rec.get("names", {}).get("iso") or rec["id"],
                "category": rec.get("category", ""),
                "ductile": bool(rec.get("ductile", True)),
                "yield_mpa": rec.get("yield"),
                "uts_mpa": rec.get("uts"),
                "young_mpa": rec.get("E"),
                "density": rec.get("density"),
                "designations": dict(rec.get("names", {}) or {}),
            }
        )
    return out


def inspect_kst_metadata(path: str | Path) -> dict[str, Any]:
    """Read project.json metadata from a .kst zip archive without loading OpenCASCADE/GUI."""
    p = Path(path)
    if not p.is_file():
        raise FileNotFoundError(f"KStruct project not found: {p}")
    with zipfile.ZipFile(p, "r") as zf:
        raw = zf.read("project.json")
        doc = json.loads(raw.decode("utf-8"))
        has_mesh = "mesh.npz" in zf.namelist()
    return {
        "path": str(p),
        "format": doc.get("format", "kstruct"),
        "version": doc.get("version"),
        "mesh_quality": doc.get("mesh_quality", "normal"),
        "standard_id": doc.get("standard_id", "iso"),
        "has_cached_mesh": has_mesh,
        "parts": doc.get("parts", []),
        "fixture_count": len(doc.get("fixtures", [])),
        "load_count": len(doc.get("loads", [])),
        "case_count": len(doc.get("cases", [])),
    }


def _verdict_str(v: Any) -> str:
    name = getattr(v, "name", str(v)).upper()
    if name == "OK":
        return "pass"
    if name == "WARN":
        return "warn"
    return "fail"


def solve_headless(
    *,
    project_path: str | Path | None = None,
    sample: str | None = None,
    mesh_quality: str | None = None,
    material_id: str | None = None,
    out_json: str | Path | None = None,
) -> dict[str, Any]:
    """Run static FEA headlessly on a .kst project or built-in sample and return a JSON-ready summary."""
    from kstruct import standards
    from kstruct.fem import generate_mesh, pardiso, solve_static
    from kstruct.project_io import load_project, load_project_mesh
    from kstruct.report.summary import summarize

    if project_path:
        p = Path(project_path)
        project = load_project(p)
        cached_mesh = None if mesh_quality else load_project_mesh(p, project)
    elif sample == "bracket" or not project_path:
        from kstruct.geometry.face_info import face_at
        from kstruct.geometry.samples import l_bracket
        from kstruct.model import FaceRef, Fixture, FixtureKind, Load, LoadKind, Part, Project

        shape = l_bracket()
        mat = material_id or "s235"
        project = Project(parts=[Part(0, "bracket", shape, mat)])
        project.fixtures = [
            Fixture(FixtureKind.FIXED, [FaceRef(0, face_at(shape, (0, 30, 40)))])
        ]
        project.loads = [
            Load(LoadKind.FORCE, [FaceRef(0, face_at(shape, (90, 30, 8)))], vector=(0, 0, -2000.0))
        ]
        cached_mesh = None
    else:
        raise ValueError(f"Unsupported sample: {sample}")

    if mesh_quality:
        project.mesh_quality = mesh_quality
    all_mats = standards.materials()
    if material_id:
        if material_id not in all_mats:
            raise ValueError(f"Unknown material_id: {material_id}")
        for part in project.parts:
            part.material_id = material_id

    mesh = cached_mesh or generate_mesh(project, project.mesh_quality)
    mat_map = {part.id: all_mats[part.material_id] for part in project.parts}
    result = solve_static(project, mesh, mat_map)

    std_id = getattr(project, "standard_id", "iso") or "iso"
    pack = standards.pack(std_id)
    summary = summarize(project, result, pack)

    peak_vm = max((float(ps.max_stress) for ps in summary.parts), default=float(result.von_mises.max()))
    payload: dict[str, Any] = {
        "source": str(project_path) if project_path else f"sample:{sample or 'bracket'}",
        "mesh_quality": project.mesh_quality,
        "elements": int(len(mesh.tets)),
        "solver": "PARDISO" if pardiso.available() else "SuperLU",
        "safety_factor": round(float(summary.governing_fos), 3),
        "max_von_mises_mpa": round(peak_vm, 2),
        "max_disp_mm": round(float(summary.max_disp), 4),
        "verdict": _verdict_str(summary.verdict),
        "headline": summary.headline,
        "advice": list(summary.advice or []),
        "parts": [
            {
                "part_id": ps.part_id,
                "name": ps.name,
                "material": ps.material,
                "max_stress_mpa": round(float(ps.max_stress), 2),
                "governing_fos": round(float(ps.governing_fos), 3),
                "max_disp_mm": round(float(ps.max_disp), 4),
                "verdict": _verdict_str(ps.verdict),
            }
            for ps in summary.parts
        ],
    }

    if out_json:
        dest = Path(out_json)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    return payload


def cli_solve(argv: list[str]) -> int:
    """CLI handler for `kstruct solve <file.kst | --sample bracket> [--mesh ...] [--material ...] [--out ...]`."""
    import argparse

    parser = argparse.ArgumentParser(prog="kstruct solve", description="Run KStruct static FEA headlessly")
    parser.add_argument("project", nargs="?", default=None, help="Path to .kst project file")
    parser.add_argument("--sample", default=None, help="Built-in sample to solve (e.g. bracket)")
    parser.add_argument("--mesh", default=None, choices=["coarse", "normal", "fine", "very_fine"])
    parser.add_argument("--material", default=None, help="Override material id for all parts (e.g. s235, sus304)")
    parser.add_argument("--out", default=None, help="Write JSON result to path")
    args = parser.parse_args(argv)

    if not args.project and not args.sample:
        parser.error("Provide a .kst project path or --sample bracket")

    payload = solve_headless(
        project_path=args.project,
        sample=args.sample,
        mesh_quality=args.mesh,
        material_id=args.material,
        out_json=args.out,
    )
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0 if payload["verdict"] != "fail" else 2
