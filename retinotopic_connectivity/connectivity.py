import subprocess
import os
import fnmatch
import numpy as np
import nibabel as nib
from pathlib import Path
from typing import List, Optional, Tuple
from filelock import FileLock
import matplotlib.pyplot as plt
from matplotlib.colors import LogNorm
from matplotlib.ticker import FormatStrFormatter
import matplotlib.colors as mcolors
import json
import shutil
from utils import save_figure
from fit_gaussian_connectivity import (
    fit_matrix_rows,
    plot_diagonal_observed_vs_expected,
    plot_eccentricity_profile_vs_model,
    plot_gaussian_mu_and_diagonal_deviation,
    fit_matrix_rows_fixed_mu,
    plot_diag_observed_vs_expected_fixed_mu,
    plot_gaussian_profile_fixed_mu,
    plot_deviation_from_expected,
    plot_deviation_from_expected_fixed_mu,
    plot_sigma_vs_eccentricity,
    fit_matrix_rows_truncated,
    plot_diag_observed_vs_expected_truncated,
    plot_gaussian_profile_truncated,
    plot_deviation_from_expected_truncated,
    plot_diag_observed_vs_expected_truncated_fixed_mu,
    plot_gaussian_profile_truncated_fixed_mu,
    plot_deviation_from_expected_truncated_fixed_mu,
    plot_sigma_vs_eccentricity_truncated_fixed_mu,
    plot_sigma_vs_eccentricity_truncated,
    plot_mean_deviation_with_sem,
)
from diagonal_to_braplot import compute_shell_vals, plot_radial_shells
from matplotlib import cm, colors as mpl_colors
from matrix_to_dva import plot_dva_bar
from concurrent.futures import ProcessPoolExecutor

# ---------------------------------------------------------------------
# Visual area labels (Benson-style)
# ---------------------------------------------------------------------
AREA_LABELS = ["V1", "V2", "V3", "hV4", "VO1", "VO2", "LO1", "LO2", "TO1", "TO2", "V3b", "V3a"]

def read_label_json(label_json: Optional[Path]):
    """
    Read an optional Brainlife-style label.json and return:
      - label_entries: full JSON entries, for export
      - label_map: voxel_value -> name, for plotting
    """
    if label_json is None:
        return None, None

    with open(label_json, "r") as f:
        label_entries = json.load(f)

    label_map = {}
    for item in label_entries:
        if "voxel_value" not in item:
            continue

        voxel_value = int(item["voxel_value"])
        if voxel_value == 0:
            continue

        label_map[voxel_value] = item.get("name", str(voxel_value))

    return label_entries, label_map

_FS_LUT_SEARCH_PATHS = [
    Path(os.environ.get("FREESURFER_HOME", "")) / "FreeSurferColorLUT.txt",
    Path("/usr/local/freesurfer/FreeSurferColorLUT.txt"),
    Path("/opt/freesurfer/FreeSurferColorLUT.txt"),
    Path(__file__).parent / "FreeSurferColorLUT.txt",   # bundled fallback
]

def _find_freesurfer_lut() -> Optional[Path]:
    for p in _FS_LUT_SEARCH_PATHS:
        if p.exists():
            return p
    return None

def _read_freesurfer_lut(lut_path: Path):
    """Parse a FreeSurferColorLUT.txt file into (label_entries, label_map)."""
    label_entries = []
    label_map = {}
    with open(lut_path) as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            parts = line.split()
            if len(parts) < 2:
                continue
            try:
                voxel_value = int(parts[0])
            except ValueError:
                continue
            if voxel_value == 0:
                continue
            name = parts[1]
            label_map[voxel_value] = name
            label_entries.append({"name": name, "voxel_value": voxel_value})
    return label_entries, label_map


def get_parc_labels(parc_map: Path):
    data = np.squeeze(nib.load(str(parc_map)).get_fdata())
    labels = sorted(int(v) for v in np.unique(data) if v > 0)
    return labels


def make_parc_label_json(parc_map: Path):
    labels = [{"name": "self-loop", "desc": "index(x,x) is the diagonal"}]

    for idx, value in enumerate(get_parc_labels(parc_map), start=1):
        labels.append({
            "name": f"parcel_{value}",
            "label": str(value),
            "voxel_value": value,
        })

    return labels


def parse_parc_label_selection(spec, available: List[int], label_map: Optional[dict] = None):
    """
    Parse a selection of parcellation labels.

    `spec` can be a list or a comma-separated string mixing voxel values
    ("5"), inclusive ranges ("10-20"), names from label.json ("V1"), or
    glob/wildcard patterns ("ctx-lh-*", "ctx-rh-?").
    Returns the selected voxel values in the given order (duplicates removed),
    or None when nothing / "all" is requested.
    """
    if spec is None:
        return None
    if isinstance(spec, (list, tuple)):
        tokens = [str(t).strip() for t in spec]
    else:
        tokens = [t.strip() for t in str(spec).split(",")]
    tokens = [t for t in tokens if t]
    if not tokens or (len(tokens) == 1 and tokens[0].lower() == "all"):
        return None

    name_to_value = {}
    if label_map:
        name_to_value = {str(name).lower(): v for v, name in label_map.items()}

    available_set = set(available)
    selected = []
    for tok in tokens:
        if tok.lower() in name_to_value:
            values = [name_to_value[tok.lower()]]
        elif "*" in tok or "?" in tok:
            # glob/wildcard pattern matched against label names (case-insensitive)
            matched = [v for name, v in name_to_value.items()
                       if fnmatch.fnmatch(name, tok.lower())]
            if not matched:
                print(f"[WARNING] parc_labels: pattern '{tok}' matched no labels — skipping.")
                continue
            values = matched
        elif tok.lstrip("-").isdigit():
            values = [int(tok)]
        elif "-" in tok and all(p.strip().isdigit() for p in tok.split("-", 1)):
            lo, hi = (int(p) for p in tok.split("-", 1))
            if lo > hi:
                raise ValueError(f"Invalid label range '{tok}' (start > end).")
            values = [v for v in range(lo, hi + 1) if v in available_set]
        else:
            raise ValueError(
                f"Unknown parcellation label '{tok}'. Use voxel values, ranges "
                f"(e.g. 10-20), names, or glob patterns (e.g. ctx-lh-*) from label.json."
            )

        for v in values:
            if v not in available_set:
                # Label exists in label.json but has no voxels in this subject's
                # parcellation (e.g. a small region that was excluded or is absent).
                # Warn and skip rather than crash — downstream rows/columns for
                # genuinely missing regions would be all-zero anyway.
                print(
                    f"[WARNING] parc_labels: label {v!r} (from token '{tok}') "
                    f"has no voxels in the parcellation image — skipping."
                )
                continue
            if v not in selected:
                selected.append(v)

    if not selected:
        raise ValueError(
            f"parc_labels='{spec}' did not match any label present in the "
            f"parcellation image. Available values: {sorted(available_set)[:20]}"
            f"{'...' if len(available_set) > 20 else ''}."
        )
    return selected


def make_parc_subset_image(parc_map: Path, values: List[int], out_path: Path) -> Path:
    """
    Keep only `values` in the parcellation and renumber them 1..K
    (in the given order), so the matrix is K x K.
    """
    img = nib.load(str(parc_map))
    data = np.squeeze(img.get_fdata())

    out = np.zeros(data.shape, dtype=np.int32)
    for new_idx, value in enumerate(values, start=1):
        out[data == value] = new_idx

    out_img = nib.Nifti1Image(out, img.affine, img.header)
    out_img.set_data_dtype(np.int32)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    nib.save(out_img, str(out_path))
    return out_path


def make_parc_subset_label_json(values: List[int], label_entries: Optional[list] = None):
    """label.json for a label subset, in matrix order, keeping original voxel values."""
    by_value = {}
    for item in label_entries or []:
        if "voxel_value" in item:
            by_value[int(item["voxel_value"])] = item

    labels = [{"name": "self-loop", "desc": "index(x,x) is the diagonal"}]
    for value in values:
        if value in by_value:
            labels.append(dict(by_value[value]))
        else:
            labels.append({
                "name": f"parcel_{value}",
                "label": str(value),
                "voxel_value": value,
            })
    return labels


def extract_parcel_mask(parc_map: Path, parcel_value: int, out_path: Path) -> Path:
    if out_path.exists():
        return out_path

    img = nib.load(str(parc_map))
    data = np.squeeze(img.get_fdata())

    mask = (data == parcel_value).astype(np.uint8)
    out_img = nib.Nifti1Image(mask, img.affine, img.header)
    out_img.set_data_dtype(np.uint8)
    nib.save(out_img, str(out_path))

    return out_path

def merge_parcellations(
    primary_path: Path,
    extra_specs: List[Tuple[Path, str]],
    label_map: Optional[dict],
    out_path: Path,
) -> Path:
    """
    Merge labels from extra atlas volumes into a copy of the primary parcellation.

    For each (atlas_path, label_spec) pair in extra_specs:
    - Loads the atlas volume (must have the same voxel space as primary)
    - Selects the requested labels using parse_parc_label_selection
    - Writes non-overlapping voxels into the merged volume (primary wins on conflict)

    FreeSurfer's atlas label values are non-overlapping across atlases by design
    (aparc+aseg: 1-2035, wmparc adds 3000-5002, a2009s: 11000-12175), so
    numeric conflicts are rare in practice.

    Returns out_path.
    """
    primary_img = nib.load(str(primary_path))
    merged = np.squeeze(primary_img.get_fdata()).astype(np.int32).copy()
    affine = primary_img.affine
    header = primary_img.header

    # Diagnostic: list what .mgz files exist in the mri/ dir before processing
    if extra_specs:
        mri_dir = extra_specs[0][0].parent
        available_mgz = sorted(mri_dir.glob("*.mgz")) if mri_dir.exists() else []
        print(f"[INFO] merge_parcellations: mri dir = {mri_dir} (exists={mri_dir.exists()})")
        print(f"[INFO] merge_parcellations: available .mgz files: {[f.name for f in available_mgz]}")

    for atlas_path, label_spec in extra_specs:
        try:
            extra_img = nib.load(str(atlas_path))
        except Exception as e:
            mri_dir = atlas_path.parent
            available_mgz = sorted(mri_dir.glob("*.mgz")) if mri_dir.exists() else []
            print(
                f"[WARNING] merge_parcellations: could not load {atlas_path} — {e}\n"
                f"  Available in {mri_dir}: {[f.name for f in available_mgz] or '(directory not accessible)'}"
            )
            continue
        extra_data = np.squeeze(extra_img.get_fdata()).astype(np.int32)

        if extra_data.shape != merged.shape:
            raise ValueError(
                f"merge_parcellations: shape mismatch — primary {merged.shape} "
                f"vs {atlas_path.name} {extra_data.shape}. "
                "All atlas files must share the same voxel grid."
            )

        avail = [int(v) for v in np.unique(extra_data) if v != 0]
        selected = parse_parc_label_selection(label_spec, avail, label_map)
        if selected is None:
            selected = avail

        for val in selected:
            extra_mask = extra_data == val
            overlap = int(np.sum(extra_mask & (merged != 0)))
            new_voxels = int(np.sum(extra_mask & (merged == 0)))
            label_name = label_map.get(val, "?") if label_map else "?"
            if overlap > 0:
                print(
                    f"[WARNING] merge_parcellations: label {val} ({label_name}) "
                    f"from {atlas_path.name}: {overlap} voxels already assigned — primary wins."
                )
            if new_voxels == 0:
                print(
                    f"[WARNING] merge_parcellations: label {val} ({label_name}) "
                    f"from {atlas_path.name} has no non-overlapping voxels — skipping."
                )
                continue
            merged[extra_mask & (merged == 0)] = val
            print(
                f"[INFO] merge_parcellations: added label {val} ({label_name}) "
                f"from {atlas_path.name}: {new_voxels} voxels."
            )

    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_img = nib.Nifti1Image(merged, affine, header)
    out_img.set_data_dtype(np.int32)
    nib.save(out_img, str(out_path))
    print(f"[INFO] merge_parcellations: merged atlas saved to {out_path}")
    return out_path


def run_parcellation_pairwise(
    tract_tck: Path,
    parc_map: Path,
    outdir: Path,
    ends_only: bool,
    roi_order: bool,
    color_map: str,
    log_scale: bool,
    vmin: Optional[float],
    vmax: Optional[float],
    zero_diagonal: bool = True,
    symmetric: bool = True,
    n_jobs: int = 1,
    label_json: Optional[Path] = None,
    label_map: Optional[dict] = None,
    selected_labels: Optional[List[int]] = None,
):
    n_jobs = max(1, int(n_jobs))
    outdir.mkdir(parents=True, exist_ok=True)

    labels = selected_labels if selected_labels else get_parc_labels(parc_map)
    n_labels = len(labels)

    if label_map is None:
        _, label_map = read_label_json(label_json)

    if label_map is not None:
        plot_labels = [label_map.get(v, str(v)) for v in labels]
    else:
        plot_labels = [str(v) for v in labels]
    
    roi_dir = outdir / "ROIs"
    roi_dir.mkdir(exist_ok=True)

    tck_dir = outdir / "tcks"
    tck_dir.mkdir(exist_ok=True)

    parcel_masks = {
        value: extract_parcel_mask(
            parc_map,
            value,
            roi_dir / f"parcel_{value}.nii.gz",
        )
        for value in labels
    }

    M = np.zeros((n_labels, n_labels), dtype=float)

    if zero_diagonal:
        np.fill_diagonal(M, 0.0)

    tasks = []

    for i, val_i in enumerate(labels):
        for j, val_j in enumerate(labels):
            if j < i:
                continue

            if zero_diagonal and i == j:
                continue

            roi1 = parcel_masks[val_i]
            roi2 = parcel_masks[val_j]

            tck_out = tck_dir / f"parcel_{val_i}_parcel_{val_j}.tck"

            tasks.append(
                (i, j, tract_tck, roi1, roi2, tck_out, ends_only, roi_order)
            )

    results = parallel_map(_compute_area_pair_density, tasks, n_jobs)

    for i, j, density in results:
        M[i, j] = density
        if symmetric:
            M[j, i] = density

    np.savetxt(outdir / "matrix.csv", M, delimiter=",", fmt="%.6f")

    cmap = resolve_cmap(color_map)

    plot_area_matrix(
        M,
        "Parcellation structural connectivity",
        outdir / "matrix",
        plot_labels,
        cmap=cmap,
        vmin=vmin,
        vmax=vmax,
        log_scale=log_scale,
    )

    return M

def init_output_layout(outdir: Path, work_root: Optional[Path] = None):
    """
    Public layout:
      <parent_of_outdir>/
        output/
          _work/            (or `work_root`, if given)
        figures/
          images.json
          images/
        matrices/
          index.json
          label.json
          csv/

    Here, `outdir` is the internal working/output directory, and
    figures/matrices are created next to it. `work_root`, if provided,
    relocates the heavy intermediate computation directory (ROIs/tcks/etc.)
    away from `outdir` entirely, e.g. onto fast local scratch storage.
    """
    root_dir = outdir.parent

    figures_dir = root_dir / "figures"
    images_dir = figures_dir / "images"

    matrices_dir = root_dir / "matrices"
    csv_dir = matrices_dir / "csv"

    work_dir = Path(work_root) if work_root is not None else (outdir / "_work")

    images_dir.mkdir(parents=True, exist_ok=True)
    csv_dir.mkdir(parents=True, exist_ok=True)
    work_dir.mkdir(parents=True, exist_ok=True)

    return {
        "root_dir": root_dir,
        "figures_dir": figures_dir,
        "images_dir": images_dir,
        "matrices_dir": matrices_dir,
        "csv_dir": csv_dir,
        "work_dir": work_dir,
    }

def make_area_label_json():
    labels = [{"name": "self-loop", "desc": "index(x,x) is the diagonal"}]
    for i, area in enumerate(AREA_LABELS, start=1):
        labels.append({
            "name": area,
            "label": area,
            "voxel_value": i,
        })
    return labels


def make_bin_label_json(ecc_bins: List[str]):
    labels = [{"name": "self-loop", "desc": "index(x,x) is the diagonal"}]
    for i, ecc in enumerate(ecc_bins, start=1):
        labels.append({
            "name": ecc,
            "label": ecc,
            "voxel_value": i,
        })
    return labels


def _flatten_relpath(path: Path, root: Path) -> str:
    """
    Make exported filenames unique while preserving provenance.
    Example:
      gaussian_fits/gaussian_fit/params.csv
      -> gaussian_fits__gaussian_fit__params.csv
    """
    rel = path.relative_to(root)
    parts = list(rel.parts)
    if len(parts) == 1:
        return parts[0]

    stem = "__".join(parts[:-1] + [Path(parts[-1]).stem])
    suffix = Path(parts[-1]).suffix
    return f"{stem}{suffix}"


def export_artifacts_and_write_manifests(
    work_root: Path,
    outdir: Path,
    label_entries: list,
):
    """
    Move all exported PNG/JPG/SVG/GIF into figures/images/
    Move all CSV into matrices/csv/
    Then write:
      figures/images.json
      matrices/index.json
      matrices/label.json

    Intermediates such as .nii.gz, .tck remain in _work/.
    """
    layout = init_output_layout(outdir, work_root=work_root)
    images_dir = layout["images_dir"]
    csv_dir = layout["csv_dir"]
    figures_dir = layout["figures_dir"]
    matrices_dir = layout["matrices_dir"]

    image_entries = []
    matrix_entries = []

    image_exts = {".png", ".jpg", ".jpeg", ".svg", ".gif"}

    # Export all images
    for p in sorted(work_root.rglob("*")):
        if not p.is_file():
            continue

        suffix = p.suffix.lower()

        if suffix in image_exts:
            export_name = _flatten_relpath(p, work_root)
            dst = images_dir / export_name
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(p), str(dst))

            image_entries.append({
                "filename": f"images/{export_name}",
                "name": Path(export_name).stem,
                "desc": "Connectivity figure",
            })

        elif suffix == ".csv":
            export_name = _flatten_relpath(p, work_root)
            dst = csv_dir / export_name
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(p), str(dst))

            matrix_entries.append({
                "filename": export_name,
                "unit": "streamline_density",
                "name": Path(export_name).stem,
                "desc": "Connectivity matrix",
            })

    with open(figures_dir / "images.json", "w") as f:
        json.dump({"images": image_entries}, f, indent=2)

    with open(matrices_dir / "index.json", "w") as f:
        json.dump(matrix_entries, f, indent=2)

    with open(matrices_dir / "label.json", "w") as f:
        json.dump(label_entries, f, indent=2)

def parse_bin_range(x: str):
    x = str(x).replace("-", "_")
    return map(float, x.split("_"))

def normalize_tag(x):
    if x is None:
        return "all"
    x = str(x)
    return "all" if x.lower() == "all" else x

def parallel_map(func, tasks, n_jobs):
    n_jobs = max(1, int(n_jobs))
    if n_jobs == 1:
        return [func(t) for t in tasks]
    chunksize = max(1, len(tasks) // max(1, n_jobs * 8))
    with ProcessPoolExecutor(max_workers=n_jobs) as ex:
        return list(ex.map(func, tasks, chunksize=chunksize))


def _build_roi_pair(task):
    (
        e, polar,
        ecc_map, polar_map,
        roi_dir, inter_dir,
        areaA_mask, areaB_mask,
        visual_area_a, visual_area_b
    ) = task

    polar_tag = normalize_tag(polar)

    if polar_tag == "all":
        roi_tmp = make_subject_patch_mask(ecc_map, None, e, None, roi_dir / "ecc")
    else:
        roi_tmp = make_subject_patch_mask(ecc_map, polar_map, e, polar, roi_dir / "ecc_polar")

    roiA = intersect_masks(
        roi_tmp,
        areaA_mask,
        inter_dir / f"{visual_area_a}_ecc{e}_polar{polar_tag}.nii.gz"
    )

    roiB = intersect_masks(
        roi_tmp,
        areaB_mask,
        inter_dir / f"{visual_area_b}_ecc{e}_polar{polar_tag}.nii.gz"
    )

    return (e, polar_tag, roiA, roiB)

def _compute_bin_by_bin_matrix_cell_precomputed(task):
    (
        i, j, e1, e2,
        roiA_cache, roiB_cache,
        areaA_cache, areaB_cache,
        tract_tck, polar_bins, outdir,
        visual_area_a, visual_area_b,
        ends_only, roi_order,
    ) = task

    polar_densities = {}

    for polar in polar_bins:
        polar_tag = normalize_tag(polar)

        roi1 = roiA_cache[(e1, polar_tag)]
        roi2 = roiB_cache[(e2, polar_tag)]

        a1 = areaA_cache[(e1, polar_tag)]
        a2 = areaB_cache[(e2, polar_tag)]

        if a1 == 0 or a2 == 0:
            polar_densities[polar_tag] = 0.0
            continue

        tck_out = outdir / "tcks" / f"{visual_area_a}_{visual_area_b}_{e1}_{e2}_polar{polar_tag}.tck"

        if not tck_out.exists():
            count = run_tckedit(
                tract_tck,
                roi1,
                roi2,
                tck_out,
                ends_only=ends_only,
                roi_order=roi_order,
            )
        else:
            try:
                count = int(
                    subprocess.check_output(["tckinfo", str(tck_out), "-count"])
                    .decode()
                    .split()[-1]
                )
            except Exception:
                count = 0

        area = (a1 + a2) / 2.0 if (a1 > 0 and a2 > 0) else max(a1, a2)
        polar_densities[polar_tag] = (count / area) if area > 0 else 0.0

    return i, j, polar_densities
    
def resolve_cmap(color_map):
    """
    Normalize color_map into a valid matplotlib colormap or cmap name.

    Accepts
    -------
    - None / ""                        -> default "viridis"
    - matplotlib colormap object       -> returned as is
    - "viridis"                        -> valid matplotlib cmap name
    - "#440154" or "red"               -> converted to smooth custom cmap
    - "red,blue,green"                 -> first entry only (global/single-matrix mode)
    """
    if color_map is None or color_map == "":
        return "viridis"

    # already a matplotlib colormap object
    if isinstance(color_map, mpl_colors.Colormap):
        return color_map

    # ensure string handling from here onward
    if not isinstance(color_map, str):
        raise TypeError(
            f"color_map must be a string or matplotlib Colormap, got {type(color_map)}"
        )

    # multiple colors -> keep only first for single-matrix modes
    if "," in color_map:
        color_map = color_map.split(",")[0].strip()

    # valid matplotlib cmap name
    try:
        plt.get_cmap(color_map)
        return color_map
    except Exception:
        pass

    # valid single color -> build smooth colormap
    try:
        mcolors.to_rgb(color_map)
        return make_smooth_colormap(color_map, name=f"custom_{color_map}")
    except Exception:
        return "viridis"

def _compute_area_pair_density(task):
    i, j, tract_tck, roi1, roi2, tck_out, ends_only, roi_order = task

    tck_out.parent.mkdir(parents=True, exist_ok=True)

    if not tck_out.exists():
        count = run_tckedit(
            tract_tck,
            roi1,
            roi2,
            tck_out,
            ends_only=ends_only,
            roi_order=roi_order,
        )
    else:
        try:
            count = int(
                subprocess.check_output(["tckinfo", str(tck_out), "-count"])
                .decode()
                .split()[-1]
            )
        except Exception:
            count = 0

    a1 = mask_area(roi1, roi1)
    a2 = mask_area(roi2, roi2)
    area = (a1 + a2) / 2.0 if (a1 > 0 and a2 > 0) else max(a1, a2)
    density = (count / area) if area > 0 else 0.0

    return i, j, density

def format_colorbar(cbar, data, vmin, vmax, log_scale):
    if log_scale:
        vmin_eff = vmin if vmin is not None else float(np.nanmin(data))
        vmax_eff = vmax if vmax is not None else float(np.nanmax(data))
        mid = np.sqrt(vmin_eff * vmax_eff) if vmin_eff > 0 else (vmax_eff / 10.0)
    else:
        vmin_eff = vmin if vmin is not None else float(np.nanmin(data))
        vmax_eff = vmax if vmax is not None else float(np.nanmax(data))
        mid = (vmin_eff + vmax_eff) / 2.0

    ticks = [vmin_eff, mid, vmax_eff]
    cbar.set_ticks(ticks)
    cbar.ax.yaxis.set_major_formatter(FormatStrFormatter("%.2g"))
    cbar.ax.tick_params(labelsize=12)
    cbar.set_label("Streamline density", fontsize=12)


def load_mask(path: Path):
    return np.squeeze(nib.load(str(path)).get_fdata())


_area_cache = {}


def mask_area(mask_a: Path, mask_b: Path) -> float:
    """
    Area/volume of intersection between two binary masks, in mm^3.
    Uses voxel volume from mask_a header.
    """
    key = f"{mask_a.name}_{mask_b.name}"
    if key in _area_cache:
        return _area_cache[key]

    if (not mask_a.exists()) or (not mask_b.exists()):
        _area_cache[key] = 0.0
        return 0.0

    try:
        a = load_mask(mask_a) > 0
        b = load_mask(mask_b) > 0

        min_shape = tuple(np.minimum(a.shape, b.shape))
        slicer = tuple(slice(0, m) for m in min_shape)
        a = a[slicer]
        b = b[slicer]
        inter = a & b

        voxel_vol = np.prod(nib.load(str(mask_a)).header.get_zooms()[:3])
        area = float(np.sum(inter) * voxel_vol)
    except Exception:
        area = 0.0

    _area_cache[key] = area
    return area


def intersect_masks(mask1: Path, mask2: Path, out_path: Path) -> Path:
    """
    Intersection = mask1 & mask2.
    Thread/process safe via file lock.
    """
    lock = FileLock(str(out_path) + ".lock")
    out_path.parent.mkdir(parents=True, exist_ok=True)

    with lock:
        if out_path.exists():
            return out_path

        m1_img = nib.load(str(mask1))
        m2_img = nib.load(str(mask2))

        m1 = np.squeeze(m1_img.get_fdata()) > 0
        m2 = np.squeeze(m2_img.get_fdata()) > 0

        if len(m1.shape) != 3 or len(m2.shape) != 3:
            raise ValueError(f"Mask shapes must be 3D after squeeze: {m1.shape} vs {m2.shape}")

        min_shape = tuple(np.minimum(m1.shape, m2.shape))
        slicer = tuple(slice(0, m) for m in min_shape)
        inter = (m1[slicer] & m2[slicer]).astype(np.uint8)

        out_img = nib.Nifti1Image(inter, m1_img.affine, m1_img.header)
        out_img.set_data_dtype(np.uint8)
        nib.save(out_img, str(out_path))

    return out_path


def subject_threshold_map(base_map: Path, low: float, high: float, var_type=None):
    img = nib.load(str(base_map))
    data = np.squeeze(img.get_fdata())

    if data.ndim != 3:
        raise ValueError(
            f"Expected retinotopic map to be 3D after squeeze, got shape {data.shape} for '{base_map}'."
        )

    if var_type == "angle":
        data = np.abs(data)

    mask = (data >= low) & (data <= high)
    return mask.astype(np.uint8), img


def make_subject_patch_mask(
    ecc_map: Path,
    ang_map: Optional[Path],
    ecc_range: Optional[str],
    ang_range: Optional[str],
    out_dir: Path,
) -> Path:
    """
    Create an ROI mask for a subject map.

    Supported cases:
      - ecc-only: ecc_range="0_2", ang_range=None
      - polar-only: ecc_range="all", ang_range="45_90"
      - ecc x polar: ecc_range="0_2", ang_range="45_90"
      - full mask: ecc_range="all", ang_range=None
    """
    out_dir.mkdir(parents=True, exist_ok=True)

    ecc_is_all = (ecc_range is None) or (str(ecc_range).lower() == "all")
    ang_is_all = (ang_range is None) or (str(ang_range).lower() == "all")

    # output name
    if ecc_is_all and ang_is_all:
        out = out_dir / "full.nii.gz"
    elif ecc_is_all:
        out = out_dir / f"polar_{ang_range}.nii.gz"
    elif ang_is_all:
        out = out_dir / f"ecc_{ecc_range}.nii.gz"
    else:
        out = out_dir / f"ecc_{ecc_range}_polar_{ang_range}.nii.gz"

    if out.exists():
        return out

    ecc_img = nib.load(str(ecc_map))  
    ecc_data = np.squeeze(ecc_img.get_fdata())
    
    if ecc_data.ndim != 3:
        raise ValueError(
            f"Expected eccentricity map to be 3D after squeeze, got shape {ecc_data.shape} for '{ecc_map}'."
        )

    # full mask
    if ecc_is_all and ang_is_all:
        roi = np.ones_like(np.squeeze(ecc_data), dtype=np.uint8)
        nib.save(nib.Nifti1Image(roi, ecc_img.affine, ecc_img.header), str(out))
        return out

    # ecc mask
    if ecc_is_all:
        ecc_mask = np.ones_like(np.squeeze(ecc_data), dtype=bool)
    else:
        ecc_low, ecc_high = parse_bin_range(ecc_range)
        ecc_mask, _ = subject_threshold_map(ecc_map, ecc_low, ecc_high)
        ecc_mask = ecc_mask > 0

    # polar mask
    if ang_is_all:
        ang_mask = np.ones_like(np.squeeze(ecc_data), dtype=bool)
    else:
        if ang_map is None:
            raise ValueError("ang_map is required when ang_range is not None/'all'")
        ang_low, ang_high = parse_bin_range(ang_range)
        ang_mask, _ = subject_threshold_map(ang_map, ang_low, ang_high, var_type="angle")
        ang_mask = ang_mask > 0

    roi = (ecc_mask & ang_mask).astype(np.uint8)
    nib.save(nib.Nifti1Image(roi, ecc_img.affine, ecc_img.header), str(out))
    return out


def extract_visual_area_mask(varea_img: Path, area_name: str, out_path: Path) -> Path:
    """
    Extract a binary mask for a visual area from varea.nii.gz assuming Benson labels.
    """
    if out_path.exists():
        return out_path

    if area_name not in AREA_LABELS:
        raise ValueError(f"Unknown area '{area_name}'. Valid: {AREA_LABELS}")

    val = AREA_LABELS.index(area_name) + 1  # 1-based

    img = nib.load(str(varea_img))
    data = img.get_fdata()
    mask = (data == val).astype(np.uint8)
    nib.save(nib.Nifti1Image(mask, img.affine, img.header), str(out_path))
    return out_path


def run_tckedit(track: Path, roi1: Path, roi2: Path, out_tck: Path, ends_only: bool = True, roi_order: bool = False) -> int:
    out_tck.parent.mkdir(parents=True, exist_ok=True)

    if not roi_order:
        cmd = ["tckedit", str(track), str(out_tck), "-include", str(roi1), "-include", str(roi2)]
        if ends_only:
            cmd.append("-ends_only")
        subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    else:
        tmp12 = out_tck.with_suffix(".tmp12.tck")
        tmp21 = out_tck.with_suffix(".tmp21.tck")

        cmd12 = ["tckedit", str(track), str(tmp12), "-include_ordered", str(roi1), "-include_ordered", str(roi2)]
        cmd21 = ["tckedit", str(track), str(tmp21), "-include_ordered", str(roi2), "-include_ordered", str(roi1)]
        if ends_only:
            cmd12.append("-ends_only")
            cmd21.append("-ends_only")

        subprocess.run(cmd12, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        subprocess.run(cmd21, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        subprocess.run(["tckedit", str(tmp12), str(tmp21), str(out_tck)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        tmp12.unlink(missing_ok=True)
        tmp21.unlink(missing_ok=True)

    try:
        if not out_tck.exists():
            return 0
        c = int(subprocess.check_output(["tckinfo", str(out_tck), "-count"]).decode().split()[-1])
    except Exception:
        c = 0
    return c


def plot_matrix(matrix, title, path: Path, labels, cmap="viridis", vmin=None, vmax=None, log_scale=False):
    plt.figure(figsize=(5, 4))
    mat = matrix.astype(float)

    if log_scale:
        mat = np.where(mat <= 0, 1e-6, mat)
        im = plt.imshow(mat, cmap=cmap, norm=LogNorm(vmin=vmin or float(np.nanmin(mat)), vmax=vmax or float(np.nanmax(mat))))
    else:
        im = plt.imshow(mat, cmap=cmap, vmin=vmin, vmax=vmax)

    cbar = plt.colorbar(im, label="Streamline density")
    format_colorbar(cbar, mat, vmin, vmax, log_scale)

    plt.xticks(range(len(labels)), [e.replace("_", "–") for e in labels], rotation=45)
    plt.yticks(range(len(labels)), [e.replace("_", "–") for e in labels])
    plt.xlabel("Eccentricity bins (DVA)")
    plt.ylabel("Eccentricity bins (DVA)")
    plt.title(title + (" (Log Scale)" if log_scale else ""), fontsize=10)
    plt.tight_layout()
    save_figure(path, dpi=300)
    plt.close()


def plot_dva_bar_save(shell_vals, out_png: Path, bar_x_dim: float = 100, base_width: float = 6, base_height: float = 4):
    labels = ["same DVA", "±1 DVA", "±2 DVA", "±3 DVA", "±4 DVA", "±5 DVA", "≥6 DVA"]

    means = [shell_vals[k].mean() for k in range(6)]
    sems  = [shell_vals[k].std() / np.sqrt(len(shell_vals[k])) for k in range(6)]
    far_vals = np.concatenate([v for k, v in shell_vals.items() if k >= 6])
    means.append(far_vals.mean())
    sems.append(far_vals.std() / np.sqrt(len(far_vals)))

    n_bars = len(means)
    shrink = n_bars / bar_x_dim
    fig_w = base_width * shrink if shrink < 1 else base_width
    fig_h = base_height

    bar_w = 0.70 * shrink if shrink < 1 else 0.70
    x = np.arange(n_bars) * shrink

    base_cmap = cm.hot
    trunc_cmap = mpl_colors.LinearSegmentedColormap.from_list("hot_truncated", base_cmap(np.linspace(0.0, 0.85, 256)))
    norm = mpl_colors.Normalize(vmin=min(means), vmax=max(means))
    bar_colors = list(trunc_cmap(norm(means)))

    def lighten(color, amount=0.35):
        r, g, b, a = color
        return (r + (1 - r) * amount, g + (1 - g) * amount, b + (1 - b) * amount, a)

    bar_colors[0] = lighten(bar_colors[0])
    bar_colors[1] = lighten(bar_colors[1])

    plt.figure(figsize=(fig_w, fig_h))
    plt.bar(x, means, yerr=sems, width=bar_w, color=bar_colors, capsize=0, ecolor="0.5", error_kw=dict(linewidth=1))

    ax = plt.gca()
    ax.spines["top"].set_visible(False)
    ax.spines["right"].set_visible(False)

    ymin = 0
    ymax = max(np.array(means) + np.array(sems))
    ax.set_ylim(ymin, ymax * 1.05)
    ax.set_yticks([ymin, ymax / 2, ymax])
    ax.yaxis.set_major_formatter(FormatStrFormatter("%.3f"))

    ax.set_xticks(x)
    ax.set_xticklabels(labels, rotation=30)
    plt.ylabel("Mean streamline density")

    plt.tight_layout()
    out_png.parent.mkdir(parents=True, exist_ok=True)
    plt.savefig(out_png, dpi=300)
    plt.close()


def run_all_gaussian_fitting(D, ecc_bins, out_dir: Path, fit_truncated_gaussian_normalized: bool):
    out_dir.mkdir(parents=True, exist_ok=True)

    # Gaussian free mu
    params, fitted = fit_matrix_rows(D, ecc_bins, fix_mu=False)
    gdir = out_dir / "gaussian_fit"
    gdir.mkdir(exist_ok=True)
    np.savetxt(gdir / "gaussian_params.csv", params, delimiter=",")
    np.savetxt(gdir / "gaussian_fitted_matrix.csv", fitted, delimiter=",")
    plot_diagonal_observed_vs_expected(D, fitted, ecc_bins, gdir / "diag_observed_vs_expected.png")
    plot_eccentricity_profile_vs_model(D, fitted, ecc_bins, gdir / "eccentricity_profile_obs_vs_model.png")
    plot_gaussian_mu_and_diagonal_deviation(params, D, ecc_bins, gdir)

    diag_obs = np.diag(D)
    diag_free = np.diag(fitted)
    sigma_free = params[:, 2]
    plot_deviation_from_expected(diag_obs, diag_free, sigma_free, ecc_bins, gdir / "deviation_centerline_free_mu.png")
    plot_sigma_vs_eccentricity(params, ecc_bins, gdir / "sigma_free_mu.png")

    # Gaussian fixed mu
    params_fixed, fitted_fixed = fit_matrix_rows_fixed_mu(D, ecc_bins)
    gdir = out_dir / "gaussian_fit_fixed_mu"
    gdir.mkdir(exist_ok=True)
    np.savetxt(gdir / "params_fixed_mu.csv", params_fixed, delimiter=",")
    np.savetxt(gdir / "fitted_matrix_fixed_mu.csv", fitted_fixed, delimiter=",")
    plot_diag_observed_vs_expected_fixed_mu(D, fitted_fixed, ecc_bins, gdir / "diag_observed_vs_expected_fixed_mu.png")
    plot_gaussian_profile_fixed_mu(D, fitted_fixed, ecc_bins, gdir / "profile_fixed_mu.png")
    A_fixed = params_fixed[:, 0]
    sigma_fixed = params_fixed[:, 1]
    plot_deviation_from_expected_fixed_mu(np.diag(D), A_fixed, sigma_fixed, ecc_bins, gdir / "deviation_fixed_mu_with_sigma.png")
    plot_sigma_vs_eccentricity(params_fixed, ecc_bins, gdir / "sigma_fixed_mu.png")

    # Truncated Gaussian free mu
    gdir = out_dir / "gaussian_truncated_fit"
    gdir.mkdir(exist_ok=True)
    params_trunc_free, fitted_trunc_free = fit_matrix_rows_truncated(D, ecc_bins, fix_mu=False, normalize=fit_truncated_gaussian_normalized)
    np.savetxt(gdir / "params_truncated_free_mu.csv", params_trunc_free, delimiter=",")
    np.savetxt(gdir / "fitted_matrix_truncated_free_mu.csv", fitted_trunc_free, delimiter=",")
    diag_obs = np.diag(D)
    diag_exp = np.diag(fitted_trunc_free)
    sigma_free = params_trunc_free[:, 2]
    plot_diag_observed_vs_expected_truncated(D, fitted_trunc_free, ecc_bins, gdir / "diag_observed_vs_expected_truncated_free_mu.png")
    plot_gaussian_profile_truncated(D, fitted_trunc_free, ecc_bins, gdir / "profile_truncated_free_mu.png")
    plot_deviation_from_expected_truncated(diag_obs, diag_exp, sigma_free, ecc_bins, gdir / "deviation_truncated_free_mu_with_sigma.png", xlim=(-10, 10))
    plot_sigma_vs_eccentricity_truncated(params_trunc_free, ecc_bins, gdir / "sigma_truncated_free_mu.png")
    plot_mean_deviation_with_sem(diag_obs, diag_exp, gdir / "mean_deviation_truncated_free_mu.png", title="Mean deviation — Truncated Gaussian (μ free)")

    # Truncated Gaussian fixed mu
    gdir = out_dir / "gaussian_truncated_fit_fixed_mu"
    gdir.mkdir(exist_ok=True)
    params_trunc_fixed, fitted_trunc_fixed = fit_matrix_rows_truncated(D, ecc_bins, fix_mu=True, normalize=fit_truncated_gaussian_normalized)
    np.savetxt(gdir / "params_truncated_fixed_mu.csv", params_trunc_fixed, delimiter=",")
    np.savetxt(gdir / "fitted_matrix_truncated_fixed_mu.csv", fitted_trunc_fixed, delimiter=",")
    diag_fixed = np.diag(fitted_trunc_fixed)
    sigma_fixed = params_trunc_fixed[:, 1]
    plot_diag_observed_vs_expected_truncated_fixed_mu(D, fitted_trunc_fixed, ecc_bins, gdir / "diag_observed_vs_expected_truncated_fixed_mu.png")
    plot_gaussian_profile_truncated_fixed_mu(D, fitted_trunc_fixed, ecc_bins, gdir / "profile_truncated_fixed_mu.png")
    plot_deviation_from_expected_truncated_fixed_mu(np.diag(D), diag_fixed, sigma_fixed, ecc_bins, gdir / "deviation_truncated_fixed_mu_with_sigma.png", xlim=(-10, 10))
    plot_sigma_vs_eccentricity_truncated_fixed_mu(params_trunc_fixed, ecc_bins, gdir / "sigma_truncated_fixed_mu.png")
    plot_mean_deviation_with_sem(diag_obs, diag_fixed, gdir / "mean_deviation_truncated_fixed_mu.png", title="Mean deviation — Truncated Gaussian (μ fixed)")


def run_tckedit_endpoints_in_mask(track: Path, mask: Path, out_tck: Path, ends_only: bool = True) -> None:
    """
    Filter *track* so that both streamline endpoints lie within *mask*.
    Equivalent to: tckedit track out_tck -include mask -include mask [-ends_only]
    """
    out_tck.parent.mkdir(parents=True, exist_ok=True)
    cmd = ["tckedit", str(track), str(out_tck), "-include", str(mask), "-include", str(mask), "-force"]
    if ends_only:
        cmd.append("-ends_only")
    subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)


def run_tck2connectome(
    tck: Path,
    labels: Path,
    out_csv: Path,
    n_nodes: int = 12,
    n_threads: int = 0,
) -> None:
    out_csv.parent.mkdir(parents=True, exist_ok=True)

    cmd = [
        "tck2connectome",
        str(tck),
        str(labels),
        str(out_csv),
        "-symmetric",
        "-zero_diagonal",
        "-assignment_end_voxels",
        "-scale_invnodevol",
        "-force",
        "-nthreads",
        str(n_threads),
    ]

    print("[DEBUG] Running:", " ".join(cmd))

    res = subprocess.run(cmd, capture_output=True, text=True)

    if res.returncode != 0:
        raise RuntimeError(
            "tck2connectome failed.\n"
            f"Command: {' '.join(cmd)}\n"
            f"STDOUT:\n{res.stdout}\n"
            f"STDERR:\n{res.stderr}"
        )

    if not out_csv.exists():
        raise RuntimeError(
            f"tck2connectome completed but did not create output file: {out_csv}"
        )
def run_parcellation_connectome(
    tract_tck: Path,
    parc_map: Path,
    outdir: Path,
    color_map: str,
    log_scale: bool,
    vmin: Optional[float],
    vmax: Optional[float],
    n_jobs: int = 1,
    label_json: Optional[Path] = None,
    label_map: Optional[dict] = None,
    selected_labels: Optional[List[int]] = None,
):
    n_jobs = max(1, int(n_jobs))
    outdir.mkdir(parents=True, exist_ok=True)

    if label_map is None:
        _, label_map = read_label_json(label_json)

    if selected_labels:
        # renumber the selected labels 1..K so tck2connectome builds a K x K matrix
        plot_values = list(selected_labels)
        parc_map = make_parc_subset_image(
            parc_map, plot_values, outdir / "parc_selected_labels.nii.gz"
        )
        labels = list(range(1, len(plot_values) + 1))
    else:
        labels = get_parc_labels(parc_map)
        plot_values = list(range(1, int(max(labels)) + 1))
    n_labels = len(plot_values)

    if label_map is not None:
        plot_labels = [label_map.get(v, str(v)) for v in plot_values]
    else:
        plot_labels = [str(v) for v in plot_values]

    out_csv = outdir / "matrix.csv"

    print(f"[DEBUG] parc_map: {parc_map}")
    print(f"[DEBUG] labels: min={min(labels)}, max={max(labels)}, n={len(labels)}")
    print(f"[DEBUG] tract_tck: {tract_tck}")
    print(f"[DEBUG] out_csv: {out_csv}")

    if not out_csv.exists():
        run_tck2connectome(
            tract_tck,
            parc_map,
            out_csv,
            n_nodes=n_labels,
            n_threads=n_jobs,
        )

    try:
        M = np.loadtxt(str(out_csv), delimiter=",")
        if M.shape != (n_labels, n_labels):
            print(
                f"[WARNING] Expected parcellation matrix shape "
                f"{(n_labels, n_labels)}, got {M.shape}. Filling zeros."
            )
            M = np.zeros((n_labels, n_labels))
    except Exception as e:
        print(f"[WARNING] Could not load parcellation connectome: {e}")
        M = np.zeros((n_labels, n_labels))

    cmap = resolve_cmap(color_map)

    plot_area_matrix(
        M,
        "Parcellation structural connectivity",
        outdir / "matrix",
        plot_labels,
        cmap=cmap,
        vmin=vmin,
        vmax=vmax,
        log_scale=log_scale,
        xlabel="Brain area",
        ylabel="Brain area",
    )

    return M

def make_masked_label_image(varea_img: Path, mask: Path, out_path: Path) -> Path:
    """
    Multiply *varea_img* by *mask* to produce a label image restricted to the mask.
    Preserves affine and header from *varea_img*.
    """
    out_path.parent.mkdir(parents=True, exist_ok=True)
    lock = FileLock(str(out_path) + ".lock")
    with lock:
        if out_path.exists():
            return out_path
        varea_nib = nib.load(str(varea_img))
        mask_data = np.squeeze(nib.load(str(mask)).get_fdata()) > 0
        varea_data = np.squeeze(varea_nib.get_fdata())
        masked = (varea_data * mask_data.astype(varea_data.dtype))
        out_img = nib.Nifti1Image(masked, varea_nib.affine, varea_nib.header)
        nib.save(out_img, str(out_path))
    return out_path


def plot_area_matrix(
    matrix: np.ndarray,
    title: str,
    path: Path,
    labels: List[str],
    cmap: str = "viridis",
    vmin: Optional[float] = None,
    vmax: Optional[float] = None,
    log_scale: bool = False,
    xlabel: str = "Brain area",
    ylabel: str = "Brain area",
):
    """Plot a 12×12 visual-area connectivity matrix."""
    plt.figure(figsize=(7, 6))
    mat = matrix.astype(float)

    if log_scale:
        mat = np.where(mat <= 0, 1e-6, mat)
        im = plt.imshow(mat, cmap=cmap, norm=LogNorm(vmin=vmin or float(np.nanmin(mat)), vmax=vmax or float(np.nanmax(mat))))
    else:
        im = plt.imshow(mat, cmap=cmap, vmin=vmin, vmax=vmax)

    cbar = plt.colorbar(im, label="Connectivity (invnodevol)")
    format_colorbar(cbar, mat, vmin, vmax, log_scale)

    plt.xticks(range(len(labels)), labels, rotation=45, ha="right")
    plt.yticks(range(len(labels)), labels)
    plt.xlabel(xlabel)
    plt.ylabel(ylabel)
    plt.title(title + (" (Log Scale)" if log_scale else ""), fontsize=10)
    plt.tight_layout()
    save_figure(path, dpi=300)
    plt.close()
    
def make_smooth_colormap(color, name="custom", n_colors=256, light_mix=0.9, dark_mix=0.1):
    """
    Create a smooth colormap around a base color.

    Parameters
    ----------
    color : str | hex | RGB tuple
        Base color.
    name : str
        Name of the colormap.
    n_colors : int
        Number of gradient steps.
    light_mix : float
        How much white to mix for the light end.
    dark_mix : float
        How much black to mix for the dark end.
    """

    base = np.array(mcolors.to_rgb(color))
    white = np.array([1, 1, 1])
    black = np.array([0, 0, 0])

    light = base * (1 - light_mix) + white * light_mix
    dark = base * (1 - dark_mix) + black * dark_mix

    colors = [light, base, dark]

    cmap = mcolors.LinearSegmentedColormap.from_list(name, colors, N=n_colors)

    return cmap

def run_areas_by_areas_connectome(
    tract_tck: Path,
    ecc_map: Path,
    polar_map: Optional[Path],
    varea_map: Path,
    ecc_bins: List[str],
    polar_bins: List[str],
    outdir: Path,
    ends_only: bool,
    color_map: str,
    log_scale: bool,
    vmin: Optional[float],
    vmax: Optional[float],
    n_jobs: int = 1,
):
    """
    Areas-per-eccentricity mode using MRtrix tck2connectome.

    For each eccentricity bin (and optionally each polar bin):
      1. create a combined retinotopic mask
      2. restrict the visual-area label image to that mask
      3. filter streamlines so both endpoints lie within the mask
      4. run tck2connectome -assignment_end_voxels

    Outputs are stored under: outdir/areas_by_areas_connectome/
    """
    n_areas = len(AREA_LABELS)
    ape_dir = outdir / "areas_by_areas_connectome"
    ape_dir.mkdir(parents=True, exist_ok=True)

    roi_dir = ape_dir / "ROIs"
    roi_dir.mkdir(exist_ok=True)

    tck_dir = ape_dir / "tcks"
    tck_dir.mkdir(exist_ok=True)

    if not color_map:
        color_map_list = [plt.get_cmap("viridis")] * len(ecc_bins)
    else:
        color_map_list = [resolve_cmap(c.strip()) for c in color_map.split(",")]

    if len(color_map_list) != len(ecc_bins):
        raise ValueError("Number of colors must match number of ecc bins")
    mat_dict={}
    for idx, ecc in enumerate(ecc_bins):
        cmap = color_map_list[idx]

        for polar in polar_bins:
            use_polar = polar.lower() != "all"

            # --- combined mask (ecc only or ecc x polar) ---
            if use_polar:
                combined_mask = make_subject_patch_mask(
                    ecc_map, polar_map, ecc, polar, roi_dir / "ecc_polar"
                )
                tag = f"ecc{ecc}_polar{polar}"
            else:
                combined_mask = make_subject_patch_mask(
                    ecc_map, None, ecc, None, roi_dir / "ecc"
                )
                tag = f"ecc{ecc}"

            # --- masked label image (varea restricted to combined mask) ---
            label_img = make_masked_label_image(
                varea_map, combined_mask, roi_dir / f"labels_{tag}.nii.gz"
            )

            # --- filter tractogram: both endpoints inside combined mask ---
            filtered_tck = tck_dir / f"filtered_{tag}.tck"
            if not filtered_tck.exists():
                run_tckedit_endpoints_in_mask(
                    tract_tck, combined_mask, filtered_tck, ends_only=ends_only
                )

            # --- tck2connectome ---
            out_csv = ape_dir / f"area_matrix_{tag}.csv"
            if filtered_tck.exists() and not out_csv.exists():
                run_tck2connectome(filtered_tck, label_img, out_csv, n_nodes=n_areas,n_threads=n_jobs)

            # --- load matrix and plot ---
            try:
                mat = np.loadtxt(str(out_csv), delimiter=",")
                if mat.shape != (n_areas, n_areas):
                    mat = np.zeros((n_areas, n_areas))
            except Exception:
                mat = np.zeros((n_areas, n_areas))

            ecc_label = ecc.replace("_", "–")
            if use_polar:
                polar_label = polar.replace("_", "–")
                title = f"Area connectivity  ecc {ecc_label}°  polar {polar_label}°"
            else:
                title = f"Area connectivity  ecc {ecc_label}°"
            polar_tag = normalize_tag(polar)
            ecc_tag = normalize_tag(ecc)     
            mat_dict[ecc_tag,polar_tag]=mat
            plot_area_matrix(
                mat,
                title,
                ape_dir / f"area_matrix_{tag}",
                AREA_LABELS,
                cmap=cmap,
                vmin=vmin,
                vmax=vmax,
                log_scale=log_scale,
            )
    return mat_dict

def run_areas_by_areas_pairwise(
    tract_tck: Path,
    ecc_map: Path,
    polar_map: Optional[Path],
    varea_map: Path,
    ecc_bins: List[str],
    polar_bins: List[str],
    outdir: Path,
    ends_only: bool,
    roi_order: bool,
    color_map: str,
    log_scale: bool,
    vmin: Optional[float],
    vmax: Optional[float],
    zero_diagonal: bool = True,
    symmetric: bool = True,
    n_jobs: int = 1,
):
    """
    Areas-per-bin mode using explicit pairwise ROI counting via run_tckedit().

    For each eccentricity bin (and optionally each polar bin):
      1. create a combined retinotopic mask
      2. intersect that mask with each visual area
      3. explicitly count streamlines between every pair of visual areas
         using run_tckedit(..., ends_only=..., roi_order=...)
      4. build the 12x12 density matrix manually

    Outputs are stored under: outdir/areas_by_areas_pairwise/
    """
    n_areas = len(AREA_LABELS)
    ape_dir = outdir / "areas_by_areas_pairwise"
    ape_dir.mkdir(parents=True, exist_ok=True)

    roi_dir = ape_dir / "ROIs"
    roi_dir.mkdir(exist_ok=True)

    tck_dir = ape_dir / "tcks"
    tck_dir.mkdir(exist_ok=True)

    inter_dir = roi_dir / "intersections"
    inter_dir.mkdir(exist_ok=True)

    area_masks = {
        area: extract_visual_area_mask(varea_map, area, roi_dir / f"{area}.nii.gz")
        for area in AREA_LABELS
    }

    color_map_list = [
        resolve_cmap(c.strip())
        for c in color_map.split(",")
    ] if color_map else [plt.get_cmap("viridis")] * len(ecc_bins)
    if len(color_map_list) != len(ecc_bins):
        raise ValueError("Number of colors must match number of ecc bins")
    n_jobs = max(1, int(n_jobs))
    mat_dict={}
    for idx, ecc in enumerate(ecc_bins):
        cmap = color_map_list[idx]

        for polar in polar_bins:
            polar_tag = normalize_tag(polar)
            use_polar = polar_tag != "all"

            if use_polar:
                combined_mask = make_subject_patch_mask(
                    ecc_map, polar_map, ecc, polar, roi_dir / "ecc_polar"
                )
                tag = f"ecc{ecc}_polar{polar}"
            else:
                combined_mask = make_subject_patch_mask(
                    ecc_map, None, ecc, None, roi_dir / "ecc"
                )
                tag = f"ecc{ecc}"

            area_bin_rois = {}
            for area in AREA_LABELS:
                area_bin_rois[area] = intersect_masks(
                    combined_mask,
                    area_masks[area],
                    inter_dir / f"{area}_{tag}.nii.gz",
                )

            M = np.zeros((n_areas, n_areas), dtype=float)

            if zero_diagonal:
                np.fill_diagonal(M, 0.0)
############
            tasks = []
            area_rois_list = [area_bin_rois[a] for a in AREA_LABELS]
            
            for i in range(n_areas):
                for j in range(i, n_areas):
                    if zero_diagonal and i == j:
                        continue
            
                    roi1 = area_rois_list[i]
                    roi2 = area_rois_list[j]
            
                    tck_out = tck_dir / f"{AREA_LABELS[i]}_{AREA_LABELS[j]}_{tag}.tck"
            
                    tasks.append(
                        (i, j, tract_tck, roi1, roi2, tck_out, ends_only, roi_order)
                    )
            results = parallel_map(_compute_area_pair_density, tasks, n_jobs)
            for i, j, density in results:
                M[i, j] = density
                if symmetric:
                    M[j, i] = density

            out_csv = ape_dir / f"area_matrix_{tag}.csv"
            np.savetxt(out_csv, M, delimiter=",", fmt="%.6f")

            ecc_label = ecc.replace("_", "–")
            if use_polar:
                polar_label = polar.replace("_", "–")
                title = f"Area connectivity  ecc {ecc_label}°  polar {polar_label}°"
            else:
                title = f"Area connectivity  ecc {ecc_label}°"
            polar_tag = normalize_tag(polar)
            ecc_tag = normalize_tag(ecc)     
            mat_dict[ecc_tag,polar_tag]=M
            plot_area_matrix(
                M,
                title,
                ape_dir / f"area_matrix_{tag}",
                AREA_LABELS,
                cmap=cmap,
                vmin=vmin,
                vmax=vmax,
                log_scale=log_scale,
            )
    return mat_dict
    
def run_areas_connectome(
    tract_tck: Path,
    varea_map: Path,
    outdir: Path,
    color_map: str,
    log_scale: bool,
    vmin: Optional[float],
    vmax: Optional[float],
    n_jobs: int = 1,
):
    """
    Compute a single 12x12 visual-area connectivity matrix over the full tractogram
    using MRtrix tck2connectome on the full varea label image.
    """
    n_jobs = max(1, int(n_jobs))
    n_areas = len(AREA_LABELS)
    outdir.mkdir(parents=True, exist_ok=True)

    out_csv = outdir / "area_matrix.csv"
    if not out_csv.exists():
        run_tck2connectome(
            tract_tck,
            varea_map,
            out_csv,
            n_nodes=n_areas,
            n_threads=n_jobs,
        )

    try:
        M = np.loadtxt(str(out_csv), delimiter=",")
        if M.shape != (n_areas, n_areas):
            M = np.zeros((n_areas, n_areas))
    except Exception:
        M = np.zeros((n_areas, n_areas))

    cmap = resolve_cmap(color_map)
    plot_area_matrix(
        M,
        "Visual area connectivity",
        outdir / "area_matrix",
        AREA_LABELS,
        cmap=cmap,
        vmin=vmin,
        vmax=vmax,
        log_scale=log_scale,
    )
    return M
    
def run_areas_pairwise(
    tract_tck: Path,
    varea_map: Path,
    outdir: Path,
    ends_only: bool,
    roi_order: bool,
    color_map: str,
    log_scale: bool,
    vmin: Optional[float],
    vmax: Optional[float],
    zero_diagonal: bool = True,
    symmetric: bool = True,
    n_jobs: int = 1,
):
    """
    Compute a single 12x12 visual-area connectivity matrix over the full tractogram
    using explicit pairwise ROI counting via run_tckedit().
    """
    n_jobs = max(1, int(n_jobs))
    n_areas = len(AREA_LABELS)
    outdir.mkdir(parents=True, exist_ok=True)

    roi_dir = outdir / "ROIs"
    roi_dir.mkdir(exist_ok=True)

    tck_dir = outdir / "tcks"
    tck_dir.mkdir(exist_ok=True)

    area_masks = {
        area: extract_visual_area_mask(varea_map, area, roi_dir / f"{area}.nii.gz")
        for area in AREA_LABELS
    }

    M = np.zeros((n_areas, n_areas), dtype=float)

    if zero_diagonal:
        np.fill_diagonal(M, 0.0)

    tasks = []
    area_rois_list = [area_masks[a] for a in AREA_LABELS]

    for i in range(n_areas):
        for j in range(i, n_areas):
            if zero_diagonal and i == j:
                continue

            roi1 = area_rois_list[i]
            roi2 = area_rois_list[j]

            tck_out = tck_dir / f"{AREA_LABELS[i]}_{AREA_LABELS[j]}.tck"

            tasks.append(
                (i, j, tract_tck, roi1, roi2, tck_out, ends_only, roi_order)
            )
    results = parallel_map(_compute_area_pair_density, tasks, n_jobs)
    for i, j, density in results:
        M[i, j] = density
        if symmetric:
            M[j, i] = density

    out_csv = outdir / "area_matrix.csv"
    np.savetxt(out_csv, M, delimiter=",", fmt="%.6f")
    
    cmap = resolve_cmap(color_map)
    
    plot_area_matrix(
        M,
        "Visual area connectivity",
        outdir / "area_matrix",
        AREA_LABELS,
        cmap=cmap,
        vmin=vmin,
        vmax=vmax,
        log_scale=log_scale,
    )
    return M

def run_bin_by_bin_matrix_pairwise(
    tract_tck: Path,
    ecc_map: Path,
    polar_map: Path,
    varea_map: Path,
    ecc_bins: List[str],
    polar_bins: List[str],
    visual_area_a: str,
    visual_area_b: str,
    outdir: Path,
    ends_only: bool,
    roi_order: bool,
    color_map: str,
    log_scale: bool,
    vmin: Optional[float],
    vmax: Optional[float],
    n_jobs: int = 1,
    matrix_elements: str = "eccentricity",
) -> np.ndarray:
    """
    Compute retinotopic connectivity matrices.

    matrix_elements="eccentricity"
        -> classic ecc x ecc matrices
           one per polar bin + summary across polar bins

    matrix_elements="polar"
        -> polar x polar matrices
           one per ecc bin + summary across ecc bins
    """

    n_jobs = max(1, int(n_jobs))
    outdir.mkdir(parents=True, exist_ok=True)

    roi_dir = outdir / "ROIs"
    roi_dir.mkdir(exist_ok=True)

    tck_dir = outdir / "tcks"
    tck_dir.mkdir(exist_ok=True)

    inter_dir = roi_dir / "intersections"
    inter_dir.mkdir(exist_ok=True)

    areaA_mask = extract_visual_area_mask(
        varea_map, visual_area_a, roi_dir / f"{visual_area_a}.nii.gz"
    )

    areaB_mask = extract_visual_area_mask(
        varea_map, visual_area_b, roi_dir / f"{visual_area_b}.nii.gz"
    )

    # ---------------------------------------------------------
    # build all ROI combinations
    # ---------------------------------------------------------

    tasks_roi = [
        (
            e,
            polar,
            ecc_map,
            polar_map,
            roi_dir,
            inter_dir,
            areaA_mask,
            areaB_mask,
            visual_area_a,
            visual_area_b,
        )
        for e in ecc_bins
        for polar in polar_bins
    ]

    results_roi = parallel_map(_build_roi_pair, tasks_roi, n_jobs)

    roiA_cache = {}
    roiB_cache = {}

    for e, polar_tag, roiA, roiB in results_roi:
        roiA_cache[(e, polar_tag)] = roiA
        roiB_cache[(e, polar_tag)] = roiB

    areaA_cache = {k: mask_area(v, v) for k, v in roiA_cache.items()}
    areaB_cache = {k: mask_area(v, v) for k, v in roiB_cache.items()}

    cmap = resolve_cmap(color_map)

    mat_dict = {}

    # =========================================================
    # ECCENTRICITY MATRICES
    # =========================================================

    if matrix_elements == "eccentricity":

        M_summary = np.zeros((len(ecc_bins), len(ecc_bins)), dtype=float)

        M_by_polar = {
            normalize_tag(polar): np.zeros((len(ecc_bins), len(ecc_bins)), dtype=float)
            for polar in polar_bins
        }

        tasks = []

        for i, e1 in enumerate(ecc_bins):
            for j, e2 in enumerate(ecc_bins):

                tasks.append(
                    (
                        i,
                        j,
                        e1,
                        e2,
                        roiA_cache,
                        roiB_cache,
                        areaA_cache,
                        areaB_cache,
                        tract_tck,
                        polar_bins,
                        outdir,
                        visual_area_a,
                        visual_area_b,
                        ends_only,
                        roi_order,
                    )
                )

        results = parallel_map(
            _compute_bin_by_bin_matrix_cell_precomputed,
            tasks,
            n_jobs,
        )

        for i, j, polar_densities in results:

            total_density = 0.0

            for polar_tag, density in polar_densities.items():
                M_by_polar[polar_tag][i, j] = density
                total_density += density

            M_summary[i, j] = total_density

        # summary matrix
        np.savetxt(outdir / "matrix.csv", M_summary, delimiter=",", fmt="%.6f")

        plot_matrix(
            M_summary,
            f"Retinotopic connectivity {visual_area_a}→{visual_area_b} all polar bins",
            outdir / "matrix",
            ecc_bins,
            cmap=cmap,
            vmin=vmin,
            vmax=vmax,
            log_scale=log_scale,
        )

        mat_dict[("all", "all")] = M_summary

        # per polar
        for polar_tag, M_polar in M_by_polar.items():

            safe_tag = polar_tag.replace("-", "_")

            np.savetxt(
                outdir / f"matrix_polar{safe_tag}.csv",
                M_polar,
                delimiter=",",
                fmt="%.6f",
            )

            plot_matrix(
                M_polar,
                f"Retinotopic connectivity {visual_area_a}→{visual_area_b} polar {polar_tag}",
                outdir / f"matrix_polar{safe_tag}",
                ecc_bins,
                cmap=cmap,
                vmin=vmin,
                vmax=vmax,
                log_scale=log_scale,
            )

            mat_dict[("all", polar_tag)] = M_polar

        return mat_dict

    # =========================================================
    # POLAR MATRICES
    # =========================================================

    elif matrix_elements == "polar":

        M_summary = np.zeros((len(polar_bins), len(polar_bins)), dtype=float)

        M_by_ecc = {
            normalize_tag(ecc): np.zeros((len(polar_bins), len(polar_bins)), dtype=float)
            for ecc in ecc_bins
        }

        for ecc in ecc_bins:

            ecc_tag = normalize_tag(ecc)

            for i, p1 in enumerate(polar_bins):
                for j, p2 in enumerate(polar_bins):

                    p1_tag = normalize_tag(p1)
                    p2_tag = normalize_tag(p2)

                    roi1 = roiA_cache[(ecc, p1_tag)]
                    roi2 = roiB_cache[(ecc, p2_tag)]

                    a1 = areaA_cache[(ecc, p1_tag)]
                    a2 = areaB_cache[(ecc, p2_tag)]

                    if a1 == 0 or a2 == 0:
                        density = 0.0
                    else:

                        tck_out = (
                            outdir
                            / "tcks"
                            / f"{visual_area_a}_{visual_area_b}_ecc{ecc_tag}_{p1_tag}_{p2_tag}.tck"
                        )

                        if not tck_out.exists():

                            count = run_tckedit(
                                tract_tck,
                                roi1,
                                roi2,
                                tck_out,
                                ends_only=ends_only,
                                roi_order=roi_order,
                            )

                        else:
                            try:
                                count = int(
                                    subprocess.check_output(
                                        ["tckinfo", str(tck_out), "-count"]
                                    )
                                    .decode()
                                    .split()[-1]
                                )
                            except Exception:
                                count = 0

                        area = (
                            (a1 + a2) / 2.0
                            if (a1 > 0 and a2 > 0)
                            else max(a1, a2)
                        )

                        density = (count / area) if area > 0 else 0.0

                    M_by_ecc[ecc_tag][i, j] = density
                    M_summary[i, j] += density

        # summary
        np.savetxt(outdir / "matrix.csv", M_summary, delimiter=",", fmt="%.6f")

        plot_matrix(
            M_summary,
            f"Retinotopic connectivity {visual_area_a}→{visual_area_b} all eccentricities",
            outdir / "matrix",
            polar_bins,
            cmap=cmap,
            vmin=vmin,
            vmax=vmax,
            log_scale=log_scale,
        )

        mat_dict[("all", "all")] = M_summary

        # one matrix per ecc
        for ecc_tag, M_ecc in M_by_ecc.items():

            safe_tag = ecc_tag.replace("-", "_")

            np.savetxt(
                outdir / f"matrix_ecc{safe_tag}.csv",
                M_ecc,
                delimiter=",",
                fmt="%.6f",
            )

            plot_matrix(
                M_ecc,
                f"Retinotopic connectivity {visual_area_a}→{visual_area_b} ecc {ecc_tag}",
                outdir / f"matrix_ecc{safe_tag}",
                polar_bins,
                cmap=cmap,
                vmin=vmin,
                vmax=vmax,
                log_scale=log_scale,
            )

            mat_dict[(ecc_tag, "all")] = M_ecc

        return mat_dict

    else:
        raise ValueError(
            f"Unknown matrix_elements '{matrix_elements}'"
        )
def run_single_subject_matrix(
    tract_tck: Path,
    ecc_map: Path,
    polar_map: Path,
    varea_map: Path,
    ecc_bins: List[str],
    polar_bins: List[str],
    visual_area_a: str,
    visual_area_b: str,
    outdir: Path,
    ends_only: bool,
    roi_order: bool,
    color_map: str,
    log_scale: bool,
    vmin: Optional[float],
    vmax: Optional[float],
    fit_gaussian: bool,
    fit_truncated_gaussian_normalized: bool,
    make_dva_summary: bool,
    mode: str = "bin_by_bin",
    area_matrix_method: str = "connectome",
    areas_global: bool = False,
    n_jobs: int = 1,
    matrix_elements: str = "eccentricity",
    label_json: Optional[Path] = None,
    work_dir: Optional[Path] = None,
    parc_labels=None,
    extra_parc_specs: Optional[List[Tuple[Path, str]]] = None,
    ):
    mode = str(mode).strip().lower()

    if mode not in {"area_by_area", "bin_by_bin", "parcellation"}:
        raise ValueError(
            f"Invalid mode '{mode}'. Valid options are: 'area_by_area', 'bin_by_bin', 'parcellation'."
        )

    ecc_all = (len(ecc_bins) == 1 and normalize_tag(ecc_bins[0]) == "all")
    polar_all = (len(polar_bins) == 1 and normalize_tag(polar_bins[0]) == "all")

    if mode == "bin_by_bin" and areas_global:
        raise ValueError(
            "Invalid configuration: 'areas_global=True' is only valid when mode='area_by_area'."
        )

    if mode == "bin_by_bin" and ecc_all and polar_all:
        raise ValueError(
            "Invalid configuration: mode='bin_by_bin' cannot be used with ecc_bins='all' "
            "and polar_bins='all'. Use mode='area_by_area' with areas_global=True instead."
        )

    layout = init_output_layout(outdir, work_root=work_dir)
    work_outdir = layout["work_dir"]

    if mode == "parcellation":
        label_entries, label_map = read_label_json(label_json)
        # When no label.json is supplied, try to resolve FreeSurfer label names
        # from the standard color LUT so that tokens like 'ctx-lh-fusiform' work.
        if label_map is None:
            lut_path = _find_freesurfer_lut()
            if lut_path is not None:
                print(f"[INFO] No label.json provided; using FreeSurfer LUT for name resolution: {lut_path}")
                label_entries, label_map = _read_freesurfer_lut(lut_path)
        # Apply primary atlas label filtering
        primary_avail = get_parc_labels(varea_map)
        selected_labels = parse_parc_label_selection(parc_labels, primary_avail, label_map)

        # Merge extra atlas labels if provided (all from the same FreeSurfer directory)
        effective_parc_map = varea_map
        if extra_parc_specs:
            merged_path = work_outdir / "merged_parc.nii.gz"
            effective_parc_map = merge_parcellations(
                varea_map, extra_parc_specs, label_map, merged_path
            )
            # Extra labels are pre-filtered during merge; ensure they are included
            # alongside any primary label selection.
            primary_label_set = set(primary_avail)
            extra_values = sorted(
                v for v in get_parc_labels(effective_parc_map)
                if v not in primary_label_set
            )
            if extra_values:
                if selected_labels is not None:
                    selected_labels = list(selected_labels) + extra_values
                # If selected_labels is None (all primary), merged volume already
                # contains only the filtered extra labels — None still means all. ✓
                print(f"[INFO] extra_atlases added labels: {extra_values}")

        if selected_labels:
            print(f"[INFO] Restricting parcellation to labels: {selected_labels}")

        if area_matrix_method == "connectome":
            M = run_parcellation_connectome(
            tract_tck=tract_tck,
            parc_map=effective_parc_map,
            outdir=work_outdir / "parc_connectome",
            color_map=color_map,
            log_scale=log_scale,
            vmin=vmin,
            vmax=vmax,
            n_jobs=n_jobs,
            label_json=label_json,
            label_map=label_map,
            selected_labels=selected_labels,
        )

        elif area_matrix_method == "pairwise":
            M = run_parcellation_pairwise(
                tract_tck=tract_tck,
                parc_map=effective_parc_map,
                outdir=work_outdir / "parc_pairwise",
                ends_only=ends_only,
                roi_order=roi_order,
                color_map=color_map,
                log_scale=log_scale,
                vmin=vmin,
                vmax=vmax,
                n_jobs=n_jobs,
                label_json=label_json,
                label_map=label_map,
                selected_labels=selected_labels,
            )
    
        else:
            raise ValueError(
                f"Unknown area_matrix_method '{area_matrix_method}'. "
                "Valid options are: 'connectome', 'pairwise'."
            )
    
        if selected_labels:
            label_entries = make_parc_subset_label_json(selected_labels, label_entries)
        elif label_entries is None:
            label_entries = make_parc_label_json(effective_parc_map)
        
        export_artifacts_and_write_manifests(
            work_root=work_outdir,
            outdir=outdir,
            label_entries=label_entries,
        )
    
        return {("all", "all"): M}
    
    # --------------------------------------------------
    # area_by_area
    # --------------------------------------------------
    if mode == "area_by_area":

        if areas_global:
            if area_matrix_method == "connectome":
                M = run_areas_connectome(
                    tract_tck=tract_tck,
                    varea_map=varea_map,
                    outdir=work_outdir / "areas_connectome",
                    color_map=color_map,
                    log_scale=log_scale,
                    vmin=vmin,
                    vmax=vmax,
                    n_jobs=n_jobs,
                )
            elif area_matrix_method == "pairwise":
                M = run_areas_pairwise(
                    tract_tck=tract_tck,
                    varea_map=varea_map,
                    outdir=work_outdir / "areas_pairwise",
                    ends_only=ends_only,
                    roi_order=roi_order,
                    color_map=color_map,
                    log_scale=log_scale,
                    vmin=vmin,
                    vmax=vmax,
                    zero_diagonal=True,
                    symmetric=True,
                    n_jobs=n_jobs,
                )
            else:
                raise ValueError(
                    f"Unknown area_matrix_method '{area_matrix_method}'. "
                    f"Valid options are: 'connectome', 'pairwise'."
                )

            export_artifacts_and_write_manifests(
                work_root=work_outdir,
                outdir=outdir,
                label_entries=make_area_label_json(),
            )
            return {("all", "all"): M}

        else:
            if area_matrix_method == "connectome":
                mat_dict = run_areas_by_areas_connectome(
                    tract_tck=tract_tck,
                    ecc_map=ecc_map,
                    polar_map=polar_map,
                    varea_map=varea_map,
                    ecc_bins=ecc_bins,
                    polar_bins=polar_bins,
                    outdir=work_outdir,
                    ends_only=ends_only,
                    color_map=color_map,
                    log_scale=log_scale,
                    vmin=vmin,
                    vmax=vmax,
                    n_jobs=n_jobs,
                )
            elif area_matrix_method == "pairwise":
                mat_dict = run_areas_by_areas_pairwise(
                    tract_tck=tract_tck,
                    ecc_map=ecc_map,
                    polar_map=polar_map,
                    varea_map=varea_map,
                    ecc_bins=ecc_bins,
                    polar_bins=polar_bins,
                    outdir=work_outdir,
                    ends_only=ends_only,
                    roi_order=roi_order,
                    color_map=color_map,
                    log_scale=log_scale,
                    vmin=vmin,
                    vmax=vmax,
                    n_jobs=n_jobs,
                )
            else:
                raise ValueError(
                    f"Unknown area_matrix_method '{area_matrix_method}'. "
                    f"Valid options are: 'connectome', 'pairwise'."
                )

            export_artifacts_and_write_manifests(
                work_root=work_outdir,
                outdir=outdir,
                label_entries=make_area_label_json(),
            )
            return mat_dict

    # --------------------------------------------------
    # bin_by_bin
    # --------------------------------------------------
    elif mode == "bin_by_bin":
        mat_dict = run_bin_by_bin_matrix_pairwise(
            tract_tck=tract_tck,
            ecc_map=ecc_map,
            polar_map=polar_map,
            varea_map=varea_map,
            ecc_bins=ecc_bins,
            polar_bins=polar_bins,
            visual_area_a=visual_area_a,
            visual_area_b=visual_area_b,
            outdir=work_outdir,
            ends_only=ends_only,
            roi_order=roi_order,
            color_map=color_map,
            log_scale=log_scale,
            vmin=vmin,
            vmax=vmax,
            n_jobs=n_jobs,
            matrix_elements=matrix_elements,
            )
        M = mat_dict[("all", "all")]
        if make_dva_summary:
            dva_dir = work_outdir
            dva_dir.mkdir(exist_ok=True)
            shell_vals = compute_shell_vals(M)
            plot_dva_bar(
                shell_vals,
                out_png=dva_dir / "dva_bar.png",
                bar_x_dim=95,
                base_width=4,
                y_lim=None,
                y_decimals=4,
            )
            plot_radial_shells(M, out_png=dva_dir / "dva_radial_shells.png")

        if fit_gaussian:
            run_all_gaussian_fitting(
                M,
                ecc_bins,
                work_outdir / "gaussian_fits",
                fit_truncated_gaussian_normalized,
            )

        export_artifacts_and_write_manifests(
            work_root=work_outdir,
            outdir=outdir,
            label_entries=make_bin_label_json(ecc_bins),
        )

        return mat_dict
