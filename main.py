#!/usr/bin/env python3
import argparse
import json
from pathlib import Path

from retinotopic_connectivity.connectivity import (
    run_single_subject_matrix,
    make_smooth_colormap,
)
import matplotlib.pyplot as plt
from matplotlib.colors import to_hex, to_rgb
import os

def resolve_n_jobs(n_jobs: int) -> int:
    """
    Resolve number of workers.

    Rules
    -----
    n_jobs = -1  -> use all available CPUs
    n_jobs >= 1  -> use min(n_jobs, available CPUs)
    otherwise    -> raise ValueError
    """
    max_cpus = max(1, os.cpu_count() or 1)

    if n_jobs == -1:
        return max_cpus

    if n_jobs >= 1:
        return min(n_jobs, max_cpus)

    raise ValueError("n_jobs must be -1 or >= 1")

def resolve_area_bin_colors(color_map: str, n_bins: int) -> str:
    color_map = (color_map or "").strip()

    # explicit list of colors
    if "," in color_map:
        colors = [c.strip() for c in color_map.split(",") if c.strip()]
        if len(colors) != n_bins:
            raise ValueError(
                f"Expected {n_bins} colors for areas_per_bin, got {len(colors)} "
                f"in color_map='{color_map}'."
            )
        for c in colors:
            try:
                to_rgb(c)
            except ValueError:
                raise ValueError(f"Invalid color '{c}' in color_map list.")
        return ",".join(colors)

    # default colormap
    if color_map == "":
        cmap = plt.get_cmap("viridis")
    else:
        # first try as matplotlib colormap name
        try:
            cmap = plt.get_cmap(color_map)
        except ValueError:
            # otherwise try as a single color
            try:
                to_rgb(color_map)
                cmap = make_smooth_colormap(color_map, name=f"custom_{color_map}")
            except ValueError:
                raise ValueError(
                    f"'{color_map}' is neither a valid matplotlib colormap name "
                    f"nor a valid color."
                )

    colors = [to_hex(cmap(i / max(n_bins - 1, 1))) for i in range(n_bins)]
    return ",".join(colors)
    
def _get(cfg, key, default=None):
    if cfg is None:
        return default
    return cfg.get(key, default)


def main():
    p = argparse.ArgumentParser(
        description="Compute single-subject retinotopic connectivity matrix (Brainlife app)."
    )
    p.add_argument("--tck", required=True, type=str, help="Input tractogram (.tck)")
    p.add_argument("--ecc", required=False, type=str)
    p.add_argument("--polar", required=False, type=str)
    p.add_argument("--varea", required=False, type=str)
    p.add_argument("--parc", required=False, type=str)
    p.add_argument("--outdir", required=True, type=str, help="Output directory")
    p.add_argument("--config", required=False, type=str, default=None, help="Optional config.json")
    p.add_argument("--label", required=False, type=str, default=None, help="Optional label.json")
    args = p.parse_args()
    parc = Path(args.parc) if args.parc else None
    is_parc_mode = parc is not None
    cfg = None
    if args.config:
        cfg = json.loads(Path(args.config).read_text())

    visual_area_a = _get(cfg, "visual_area_a", "V1")
    visual_area_b = _get(cfg, "visual_area_b", "V2")

    ecc_bins_str = _get(cfg, "ecc_bins", "0-2,2-4,4-6,6-8,8-90")
    polar_bins_str = _get(cfg, "polar_bins", "all")

    # normalize to underscore format used internally
    ecc_bins = [b.strip().replace("-", "_") for b in ecc_bins_str.split(",") if b.strip()]
    polar_bins = [b.strip().replace("-", "_") for b in polar_bins_str.split(",") if b.strip()]
    if len(polar_bins) == 0:
        polar_bins = ["all"]

    # detect global mode (no binning)
    is_global_mode = (
        len(ecc_bins) == 1 and ecc_bins[0].lower() == "all"
        and len(polar_bins) == 1 and polar_bins[0].lower() == "all"
    )
    
    ends_only = bool(_get(cfg, "ends_only", True))
    roi_order = bool(_get(cfg, "roi_order", False))

    log_scale = bool(_get(cfg, "log_scale", False))
    color_map = _get(cfg, "color_map", "viridis")

    range_str = _get(cfg, "range", "")
    vmin = vmax = None
    if isinstance(range_str, str) and range_str.strip():
        parts = [x.strip() for x in range_str.split(",")]
        if len(parts) == 2:
            vmin = float(parts[0])
            vmax = float(parts[1])

    fit_gaussian = bool(_get(cfg, "fit_gaussian", False))
    fit_trunc_norm = bool(_get(cfg, "fit_truncated_gaussian_normalized", False))
    make_dva_summary = bool(_get(cfg, "make_dva_summary", False))

    mode = str(_get(cfg, "mode", "bin_by_bin")).strip().lower()

    matrix_elements = str(
        _get(cfg, "matrix_elements", "eccentricity")
    ).strip().lower()
    
    valid_matrix_elements = {"eccentricity", "polar"}
    
    if matrix_elements not in valid_matrix_elements:
        raise ValueError(
            f"Invalid matrix_elements '{matrix_elements}'. "
            f"Valid options are: {sorted(valid_matrix_elements)}"
        )

    valid_modes = {"area_by_area", "bin_by_bin", "parcellation"}
    if mode not in valid_modes:
        raise ValueError(
            f"Invalid mode '{mode}'. Valid options are: 'area_by_area', 'bin_by_bin'."
        )
    # new: choose backend for area-per-bin mode
    area_matrix_method = str(_get(cfg, "area_matrix_method", "connectome")).strip().lower()
    if area_matrix_method not in {"connectome", "pairwise"}:
        raise ValueError(
            f"Invalid area_matrix_method '{area_matrix_method}'. "
            f"Valid options are: 'connectome', 'pairwise'."
        )

    outdir = Path(args.outdir)
    outdir.mkdir(parents=True, exist_ok=True)

    workdir_cfg = _get(cfg, "workdir", None)
    work_dir = Path(workdir_cfg) if workdir_cfg else None

    if is_parc_mode:
        area_matrix_method = str(_get(cfg, "area_matrix_method", "connectome")).strip().lower()
        if area_matrix_method not in {"connectome", "pairwise"}:
            raise ValueError(
                f"Invalid area_matrix_method '{area_matrix_method}'. "
                "Valid options are: 'connectome', 'pairwise'."
            )
    
        ends_only = bool(_get(cfg, "ends_only", True))
        roi_order = bool(_get(cfg, "roi_order", False))
        log_scale = bool(_get(cfg, "log_scale", False))
        color_map = _get(cfg, "color_map", "hot")
    
        n_jobs = int(_get(cfg, "n_jobs", -1))
        n_jobs = resolve_n_jobs(n_jobs)
        
        label_json = _get(cfg, "label", args.label)
        label_json = Path(label_json) if label_json else None

        # label selector: fs_labels when atlas comes from FreeSurfer, parc_labels for a direct parc file
        fs_dir_str = _get(cfg, "freesurfer", None)
        if fs_dir_str:
            parc_labels = _get(cfg, "fs_labels", _get(cfg, "parc_labels", None))
        else:
            parc_labels = _get(cfg, "parc_labels", None)

        # optional extra atlas labels from the same FreeSurfer subject directory
        # format: "wmparc:wm-lh-*,wm-rh-*;aparc.a2009s+aseg:ctx_lh_*,ctx_rh_*"
        extra_parc_specs = []
        extra_atlases_str = _get(cfg, "extra_atlases", None)
        if extra_atlases_str:
            if not fs_dir_str:
                print("[WARNING] extra_atlases requires 'freesurfer' directory in config — skipping.")
            else:
                import glob as _glob
                fs_mri = Path(fs_dir_str) / "mri"
                for item in str(extra_atlases_str).split(";"):
                    item = item.strip()
                    if not item:
                        continue
                    if ":" in item:
                        atlas_name, label_spec = item.split(":", 1)
                    else:
                        atlas_name, label_spec = item, "all"
                    atlas_name = atlas_name.strip()
                    label_spec = label_spec.strip() or "all"
                    if atlas_name == "ThalamicNuclei":
                        matches = sorted(_glob.glob(str(fs_mri / "ThalamicNuclei.*.mgz")))
                        atlas_file = Path(matches[-1]) if matches else None
                    else:
                        atlas_file = fs_mri / f"{atlas_name}.mgz"
                    if atlas_file is None:
                        print(f"[WARNING] extra_atlases: no ThalamicNuclei*.mgz found in {fs_mri} — skipping.")
                        continue
                    # Always attempt load; merge_parcellations will catch missing files
                    # and list what IS available in the mri/ directory.
                    extra_parc_specs.append((atlas_file, label_spec))
                    print(f"[INFO] extra_atlases: queued '{label_spec}' from {atlas_file}")

        run_single_subject_matrix(
            tract_tck=Path(args.tck),
            ecc_map=None,
            polar_map=None,
            varea_map=parc,
            ecc_bins=[],
            polar_bins=[],
            visual_area_a="",
            visual_area_b="",
            outdir=Path(args.outdir),
            ends_only=ends_only,
            roi_order=roi_order,
            color_map=color_map,
            log_scale=log_scale,
            vmin=None,
            vmax=None,
            fit_gaussian=False,
            fit_truncated_gaussian_normalized=False,
            make_dva_summary=False,
            mode="parcellation",
            area_matrix_method=area_matrix_method,
            n_jobs=n_jobs,
            areas_global=False,
            label_json=label_json,
            work_dir=work_dir,
            parc_labels=parc_labels,
            extra_parc_specs=extra_parc_specs if extra_parc_specs else None,
        )
        return

    
    # color handling
    if mode == "area_by_area" and not is_global_mode:
        color_map = resolve_area_bin_colors(color_map, len(ecc_bins))
    else:
        if color_map == "":
            color_map = "hot"
        else:
            try:
                color_map = plt.get_cmap(color_map)
            except ValueError:
                # otherwise try as a single color
                try:
                    to_rgb(color_map)
                    color_map = make_smooth_colormap(color_map, name=f"custom_{color_map}")
                except ValueError:
                    raise ValueError(
                        f"'{color_map}' is neither a valid matplotlib colormap name "
                        f"nor a valid color."
                    )
            
    n_jobs = int(_get(cfg, "n_jobs", -1))
    n_jobs = resolve_n_jobs(int(n_jobs))
    run_single_subject_matrix(
        tract_tck=Path(args.tck),
        ecc_map=Path(args.ecc),
        polar_map=Path(args.polar),
        varea_map=Path(args.varea),
        ecc_bins=ecc_bins,
        polar_bins=polar_bins,
        visual_area_a=visual_area_a,
        visual_area_b=visual_area_b,
        outdir=outdir,
        ends_only=ends_only,
        roi_order=roi_order,
        color_map=color_map,
        log_scale=log_scale,
        vmin=vmin,
        vmax=vmax,
        fit_gaussian=fit_gaussian,
        fit_truncated_gaussian_normalized=fit_trunc_norm,
        make_dva_summary=make_dva_summary,
        mode=mode,
        matrix_elements=matrix_elements,
        area_matrix_method=area_matrix_method,
        n_jobs=n_jobs,
        areas_global=is_global_mode,
        work_dir=work_dir,
    )


if __name__ == "__main__":
    main()
