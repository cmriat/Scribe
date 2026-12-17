"""
Application entry point — CLI argument parsing, asset preparation, and server startup.
"""

import os
import re
import time
import shutil
import logging
import argparse
import tempfile
import threading
import xml.etree.ElementTree as ET
from pathlib import Path

try:
    from lerobot.datasets.lerobot_dataset import LeRobotDataset
except ImportError:
    class LeRobotDataset:  # type: ignore[no-redef]
        pass

from scribe.data import split_repo_id
from scribe.routes import run_server
from scribe.bos_sync import DEFAULT_AUTOSAVE_INTERVAL_S, BosSync, AutoSaver
from scribe.bos_discovery import is_remote_uri
from scribe.lance_backend import LanceDataset, is_lance_root
from scribe.annotation_store import ANNOTATIONS_DIRNAME
from scribe.dataset_registry import DEFAULT_LRU_SIZE, DatasetRegistry

# ---------------------------------------------------------------------------
# Robot asset constants
# ---------------------------------------------------------------------------

SBS1_DESCRIPTION_PACKAGE = "sbs1_description"
SBS1_DESCRIPTION_ROOT = Path(__file__).resolve().parent.parent / "robot_assets" / SBS1_DESCRIPTION_PACKAGE
SBS1_WEB_URDF_FILENAME = "sbs1_dual_arm_no_camera_web.urdf"
SBS1_PREEXPANDED_URDF_PATH = Path(__file__).resolve().parent.parent / "robot_assets" / "sbs1_dual_arm_no_camera.urdf"

MARVIN_DESCRIPTION_PACKAGE = "marvin_description"
MARVIN_DESCRIPTION_ROOT = Path(__file__).resolve().parent.parent / "robot_assets" / MARVIN_DESCRIPTION_PACKAGE
MARVIN_WEB_URDF_FILENAME = "marvin_m6s_lite_750_d405ga_tjgripper_web.urdf"
MARVIN_PREEXPANDED_URDF_PATH = Path(__file__).resolve().parent.parent / "robot_assets" / "marvin_m6s_lite_750_d405ga_tjgripper.urdf"
MARVIN_FALLBACK_URDF_PATH = Path(__file__).resolve().parent.parent / "robot_assets" / "marvin_m6s_lite_750.urdf"

ROBOT_DEFAULT_DRIVER = "observation.state"

# ---------------------------------------------------------------------------
# Vendor asset config
# ---------------------------------------------------------------------------

VENDOR_ASSET_PATHS = {
    "alpine_js": "vendor/alpinejs/cdn.min.js",
    "dygraph_js": "vendor/dygraphs/dygraph.min.js",
    "tailwind_js": "vendor/tailwind/tailwindcss.js",
    "three_module": "vendor/three/three.module.js",
    "orbit_controls": "vendor/three/examples/jsm/controls/OrbitControls.js",
    "stl_loader": "vendor/three/examples/jsm/loaders/STLLoader.js",
}

LOCAL_VENDOR_DIR = Path(__file__).resolve().parent / "vendor"
ASSET_CACHE_BUSTER = int(time.time())


# ---------------------------------------------------------------------------
# Robot joint config
# ---------------------------------------------------------------------------

ROBOT_JOINT_LIMITS = {
    "joint1": (-3.1416, 2.0944),
    "joint2": (-2.9671, 0.17453),
    "joint3": (-0.087266, 3.1416),
    "joint4": (-3.0107, 3.0107),
    "joint5": (-1.7628, 1.7628),
    "joint6": (-3.0107, 3.0107),
    "g2_joint": (0.0, 0.072),
}


def _build_robot_driver_joint_map() -> dict[str, dict[str, str]]:
    drivers = {}
    for driver_key in ["observation.state", "action"]:
        joint_map = {}
        for arm in ["left", "right"]:
            for joint_index in range(1, 7):
                source_name = f"{arm}_joint{joint_index}"
                joint_map[source_name] = source_name
            joint_map[f"{arm}_gripper"] = f"{arm}_g2_joint"
        drivers[driver_key] = joint_map
    return drivers


ROBOT_DRIVER_JOINT_MAP = _build_robot_driver_joint_map()


def _build_robot_joint_limits() -> dict[str, list[float]]:
    limits = {}
    for arm in ["left", "right"]:
        for joint_name, (lower, upper) in ROBOT_JOINT_LIMITS.items():
            limits[f"{arm}_{joint_name}"] = [lower, upper]
    return limits


def _build_robot_driver_config() -> dict[str, dict]:
    driver_config = {}
    for driver_key, joint_map in ROBOT_DRIVER_JOINT_MAP.items():
        label_prefix = "action." if driver_key == "action" else ""
        fallback_prefix = "observation.state." if driver_key == "observation.state" else ""

        label_candidates = {}
        for source_name in joint_map:
            candidates = []
            if label_prefix:
                candidates.append(f"{label_prefix}{source_name}")
            candidates.append(source_name)
            if fallback_prefix:
                candidates.append(f"{fallback_prefix}{source_name}")
            label_candidates[source_name] = list(dict.fromkeys(candidates))

        driver_config[driver_key] = {
            "joint_map": joint_map,
            "label_candidates": label_candidates,
        }

    return driver_config


# ---------------------------------------------------------------------------
# Asset preparation
# ---------------------------------------------------------------------------


def _copytree_overwrite(src: Path, dst: Path) -> None:
    if dst.is_symlink() or dst.is_file():
        dst.unlink()
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(src, dst, dirs_exist_ok=True)


def prepare_frontend_vendor_assets(static_dir: Path) -> dict:
    vendor_target_dir = static_dir / "vendor"
    if LOCAL_VENDOR_DIR.exists():
        _copytree_overwrite(LOCAL_VENDOR_DIR, vendor_target_dir)

    missing = []
    status = {}
    for key, rel_path in VENDOR_ASSET_PATHS.items():
        asset_path = static_dir / rel_path
        status[key] = f"{rel_path}?v={ASSET_CACHE_BUSTER}"
        if not asset_path.exists():
            missing.append(rel_path)

    status["ready"] = len(missing) == 0
    status["missing"] = missing

    if missing:
        logging.warning(
            "frontend vendor assets missing: %s. Please run scripts/download_vendor.sh once.",
            ", ".join(missing),
        )

    return status


def _render_sbs1_dual_arm_no_camera_urdf(description_root: Path) -> str | None:
    arm_macro_path = description_root / "urdf" / "arms" / "play_g2.xacro"
    if not arm_macro_path.exists():
        return None

    arm_macro_text = arm_macro_path.read_text(encoding="utf-8")
    macro_match = re.search(
        r"<xacro:macro[^>]*name=\"play_g2_arm\"[^>]*>(?P<body>.*?)</xacro:macro>",
        arm_macro_text,
        re.DOTALL,
    )
    if macro_match is None:
        return None

    macro_body = macro_match.group("body").strip()

    def instantiate_arm(prefix: str, y_offset: float) -> str:
        arm_xml = macro_body.replace("${prefix}", prefix)
        arm_xml = arm_xml.replace("${parent}", "base_link")
        arm_xml = arm_xml.replace(
            '<xacro:insert_block name="origin"/>',
            f'<origin xyz="0 {y_offset} 0" rpy="0 0 0"/>',
        )
        return arm_xml

    left_arm_xml = instantiate_arm("left_", 0.3)
    right_arm_xml = instantiate_arm("right_", -0.3)

    return f"""<?xml version="1.0"?>
<robot name="sbs1_dual_arm_no_camera">
  <link name="world"/>

  <link name="base_link">
    <inertial>
      <origin xyz="0 0 0" rpy="0 0 0"/>
      <mass value="5.0"/>
      <inertia ixx="0.1" ixy="0.0" ixz="0.0" iyy="0.15" iyz="0.0" izz="0.2"/>
    </inertial>
    <visual>
      <origin xyz="0 0 -0.015" rpy="0 0 0"/>
      <geometry>
        <box size="0.18 0.8 0.03"/>
      </geometry>
      <material name="base_material">
        <color rgba="1.0 1.0 1.0 1.0"/>
      </material>
    </visual>
    <collision>
      <origin xyz="0 0 -0.015" rpy="0 0 0"/>
      <geometry>
        <box size="0.18 0.8 0.03"/>
      </geometry>
    </collision>
  </link>

  <joint name="world_to_base" type="fixed">
    <parent link="world"/>
    <child link="base_link"/>
    <origin xyz="0 0 0.03" rpy="0 0 0"/>
  </joint>

{left_arm_xml}

{right_arm_xml}

</robot>
"""


def prepare_sbs1_robot_assets(static_dir: Path) -> dict:
    if not SBS1_DESCRIPTION_ROOT.exists():
        logging.warning("SBS1 description root not found: %s", SBS1_DESCRIPTION_ROOT)
        return {"enabled": False}

    robot_static_dir = static_dir / "robot_description"
    robot_static_dir.mkdir(parents=True, exist_ok=True)

    package_dir = robot_static_dir / "packages" / SBS1_DESCRIPTION_PACKAGE
    _copytree_overwrite(SBS1_DESCRIPTION_ROOT, package_dir)

    if SBS1_PREEXPANDED_URDF_PATH.exists():
        urdf_content = SBS1_PREEXPANDED_URDF_PATH.read_text(encoding="utf-8")
        logging.info("Using pre-expanded SBS1 URDF: %s", SBS1_PREEXPANDED_URDF_PATH)
    else:
        urdf_content = _render_sbs1_dual_arm_no_camera_urdf(SBS1_DESCRIPTION_ROOT)

    if urdf_content is None:
        logging.warning("Failed to load/render sbs1_dual_arm_no_camera URDF")
        return {"enabled": False}

    urdf_output_path = robot_static_dir / SBS1_WEB_URDF_FILENAME
    urdf_output_path.write_text(urdf_content, encoding="utf-8")

    return {
        "enabled": True,
        "robot_model": "sbs1",
        "display_name": "SBS1 Dual Arm (Airbot 6-DOF)",
        "urdf_static_path": f"robot_description/{SBS1_WEB_URDF_FILENAME}",
        "package_static_paths": {SBS1_DESCRIPTION_PACKAGE: f"robot_description/packages/{SBS1_DESCRIPTION_PACKAGE}"},
        "drivers": _build_robot_driver_config(),
        "joint_limits": _build_robot_joint_limits(),
        "default_driver": ROBOT_DEFAULT_DRIVER,
    }


def _parse_urdf_joint_limits(urdf_xml: str) -> dict[str, list[float]]:
    limits: dict[str, list[float]] = {}
    try:
        root = ET.fromstring(urdf_xml)
    except ET.ParseError:
        return limits
    for joint in root.findall("joint"):
        name = joint.get("name")
        lim = joint.find("limit")
        if not name or lim is None:
            continue
        lo = lim.get("lower")
        hi = lim.get("upper")
        if lo is not None and hi is not None:
            try:
                limits[name] = [float(lo), float(hi)]
            except ValueError:
                pass
    return limits


def _build_marvin_driver_config() -> dict[str, dict]:
    driver_config: dict[str, dict] = {}
    for driver_key in ("observation.state", "action"):
        label_prefix = "action." if driver_key == "action" else ""
        fallback_prefix = "observation.state." if driver_key == "observation.state" else ""
        joint_map: dict[str, str] = {}
        label_candidates: dict[str, list[str]] = {}
        for arm, suffix in (("left", "L"), ("right", "R")):
            for j in range(1, 8):
                source_name = f"{arm}_joint{j}"
                urdf_joint = f"Joint{j}_{suffix}"
                joint_map[source_name] = urdf_joint
                cands = []
                if label_prefix:
                    cands.append(f"{label_prefix}{source_name}")
                cands.append(source_name)
                if fallback_prefix:
                    cands.append(f"{fallback_prefix}{source_name}")
                label_candidates[source_name] = list(dict.fromkeys(cands))
            # Drive official TJgripper prismatic finger joint (Arm_L11_Joint / Arm_R11_Joint follow via URDF <mimic>)
            g_source = f"{arm}_gripper"
            g_urdf = f"Arm_{suffix}10_Joint"
            joint_map[g_source] = g_urdf
            g_cands = []
            if label_prefix:
                g_cands.append(f"{label_prefix}{g_source}")
            g_cands.append(g_source)
            if fallback_prefix:
                g_cands.append(f"{fallback_prefix}{g_source}")
            label_candidates[g_source] = list(dict.fromkeys(g_cands))
        driver_config[driver_key] = {
            "joint_map": joint_map,
            "label_candidates": label_candidates,
        }
    return driver_config


def _inject_marvin_3d_grippers(urdf_xml: str) -> str:
    """Fallback synthetic 3D parallel gripper jaws only when official TJgripper joints are absent."""
    if 'name="Arm_L10_Joint"' in urdf_xml or 'name="Gripper_L"' in urdf_xml or "</robot>" not in urdf_xml:
        return urdf_xml

    def _arm_gripper_xml(suffix: str, rgba: str) -> str:
        return f"""
  <!-- Synthetic 3D DM parallel gripper visualization attached to flange_{suffix} (+Z = tool axis) -->
  <link name="gripper_base_{suffix}">
    <visual>
      <origin xyz="0 0 0.036" rpy="0 0 0"/>
      <geometry><box size="0.064 0.092 0.072"/></geometry>
      <material name="marvin_gripper_body_{suffix}"><color rgba="0.18 0.22 0.28 1.0"/></material>
    </visual>
  </link>
  <joint name="flange_to_gripper_{suffix}" type="fixed">
    <parent link="flange_{suffix}"/>
    <child link="gripper_base_{suffix}"/>
    <origin xyz="0 0 0" rpy="0 0 0"/>
  </joint>
  <link name="gripper_jaw1_{suffix}">
    <visual>
      <origin xyz="0 0 0" rpy="0 0 0"/>
      <geometry><box size="0.022 0.014 0.082"/></geometry>
      <material name="marvin_gripper_jaw_{suffix}"><color rgba="{rgba}"/></material>
    </visual>
  </link>
  <joint name="Gripper_{suffix}" type="prismatic">
    <parent link="gripper_base_{suffix}"/>
    <child link="gripper_jaw1_{suffix}"/>
    <origin xyz="0 0.038 0.112" rpy="0 0 0"/>
    <axis xyz="0 -1 0"/>
    <limit lower="0.0" upper="0.031" effort="10" velocity="1.0"/>
  </joint>
  <link name="gripper_jaw2_{suffix}">
    <visual>
      <origin xyz="0 0 0" rpy="0 0 0"/>
      <geometry><box size="0.022 0.014 0.082"/></geometry>
      <material name="marvin_gripper_jaw2_{suffix}"><color rgba="{rgba}"/></material>
    </visual>
  </link>
  <joint name="Gripper_{suffix}_mimic" type="prismatic">
    <parent link="gripper_base_{suffix}"/>
    <child link="gripper_jaw2_{suffix}"/>
    <origin xyz="0 -0.038 0.112" rpy="0 0 0"/>
    <axis xyz="0 1 0"/>
    <limit lower="0.0" upper="0.031" effort="10" velocity="1.0"/>
    <mimic joint="Gripper_{suffix}" multiplier="1.0" offset="0.0"/>
  </joint>
"""

    snippet = _arm_gripper_xml("L", "0.22 0.74 0.97 1.0") + _arm_gripper_xml("R", "0.98 0.57 0.24 1.0")
    return urdf_xml.replace("</robot>", snippet + "\n</robot>", 1)


def prepare_marvin_robot_assets(static_dir: Path) -> dict:
    urdf_src = MARVIN_PREEXPANDED_URDF_PATH if MARVIN_PREEXPANDED_URDF_PATH.exists() else MARVIN_FALLBACK_URDF_PATH
    if not MARVIN_DESCRIPTION_ROOT.exists() or not urdf_src.exists():
        logging.warning(
            "Marvin description assets not found: root=%s urdf=%s",
            MARVIN_DESCRIPTION_ROOT,
            urdf_src,
        )
        return {"enabled": False}

    robot_static_dir = static_dir / "robot_description"
    robot_static_dir.mkdir(parents=True, exist_ok=True)

    package_dir = robot_static_dir / "packages" / MARVIN_DESCRIPTION_PACKAGE
    _copytree_overwrite(MARVIN_DESCRIPTION_ROOT, package_dir)

    urdf_content = _inject_marvin_3d_grippers(urdf_src.read_text(encoding="utf-8"))
    urdf_output_path = robot_static_dir / MARVIN_WEB_URDF_FILENAME
    urdf_output_path.write_text(urdf_content, encoding="utf-8")
    logging.info("Loaded Marvin Pro M6S-Lite 750 URDF (+D405GA +TJgripper): %s", urdf_src)

    return {
        "enabled": True,
        "robot_model": "marvin",
        "display_name": "Marvin Pro M6S-Lite 750 (D405GA + TJgripper)",
        "urdf_static_path": f"robot_description/{MARVIN_WEB_URDF_FILENAME}",
        "package_static_paths": {MARVIN_DESCRIPTION_PACKAGE: f"robot_description/packages/{MARVIN_DESCRIPTION_PACKAGE}"},
        "drivers": _build_marvin_driver_config(),
        "joint_limits": _parse_urdf_joint_limits(urdf_content),
        # Official TJgripper prismatic stroke: raw [0=open (81.4mm), 1=closed] -> 0..0.04 m per finger
        "joint_scales": {"Arm_L10_Joint": 0.04, "Arm_R10_Joint": 0.04},
        "default_driver": ROBOT_DEFAULT_DRIVER,
        "camera_position": [1.85, -1.55, 1.38],
        "camera_target": [0.18, 0.0, 0.92],
    }


# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------


def init_logging():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s")


# ---------------------------------------------------------------------------
# CLI helpers
# ---------------------------------------------------------------------------


def _parse_bool_flag(value, flag_name: str) -> bool:
    if isinstance(value, bool):
        return value

    normalized = str(value).strip().lower()
    if normalized in {"1", "true", "t", "yes", "y", "on"}:
        return True
    if normalized in {"0", "false", "f", "no", "n", "off"}:
        return False

    raise ValueError(f"Invalid value for {flag_name}: '{value}'. Use true/false.")


def _env_bool(name: str, default: bool) -> bool:
    value = os.environ.get(name)
    if value is None:
        return default
    return _parse_bool_flag(value, name)


# ---------------------------------------------------------------------------
# Entry points
# ---------------------------------------------------------------------------


def visualize_dataset_html(
    registry: DatasetRegistry,
    episodes: list[int] | None = None,
    output_dir: Path | None = None,
    serve: bool = True,
    host: str = "127.0.0.1",
    port: int = 9090,
    force_override: bool = False,
    enable_3darm: bool = True,
    robot_model: str = "auto",
    *,
    initial_repo_id: str | None = None,
    bos_prefix: str | None = None,
    sync: BosSync | None = None,
    auto_saver: AutoSaver | None = None,
) -> Path | None:
    init_logging()

    template_dir = Path(__file__).resolve().parent / "templates"

    if output_dir is None:
        output_dir = tempfile.mkdtemp(prefix="lerobot_visualize_dataset_")

    output_dir = Path(output_dir)
    if output_dir.exists():
        if force_override:
            shutil.rmtree(output_dir)
        else:
            logging.info(f"Output directory already exists. Loading from it: '{output_dir}'")

    output_dir.mkdir(parents=True, exist_ok=True)

    static_dir = output_dir / "static"
    static_dir.mkdir(parents=True, exist_ok=True)

    if enable_3darm:
        chosen_robot = (robot_model or "auto").strip().lower()
        if chosen_robot == "auto":
            if initial_repo_id:
                try:
                    ns, name = split_repo_id(initial_repo_id)
                    ds_obj = registry.get(ns, name)
                    state_shape = ds_obj.features.get("observation.state", {}).get("shape", (14,))
                    if (state_shape and state_shape[0] == 16) or "marvin" in initial_repo_id.lower():
                        chosen_robot = "marvin"
                except Exception:
                    pass
            if chosen_robot == "auto":
                chosen_robot = "sbs1"
        if chosen_robot == "marvin":
            robot_kinematic_config = prepare_marvin_robot_assets(static_dir)
        else:
            robot_kinematic_config = prepare_sbs1_robot_assets(static_dir)
    else:
        logging.info("3D arm visualization disabled by --3darm flag")
        robot_kinematic_config = {"enabled": False}
    vendor_assets = prepare_frontend_vendor_assets(static_dir)

    if not serve:
        return output_dir
    run_server(
        registry=registry,
        episodes=episodes,
        host=host,
        port=port,
        static_folder=static_dir,
        template_folder=template_dir,
        robot_kinematic_config=robot_kinematic_config,
        vendor_assets=vendor_assets,
        initial_repo_id=initial_repo_id,
        bos_prefix=bos_prefix,
        sync=sync,
        auto_saver=auto_saver,
    )
    return output_dir


def _annotation_dir_for_local_dataset(dataset_obj) -> Path | None:
    """Where a *pinned* local dataset stores its annotation sidecars on disk.

    Returns None for hub datasets (no local sidecar) and for remote-rooted
    LanceDatasets (those are never pinned — they go through the BOS sync
    layer instead).
    """
    if not isinstance(dataset_obj, (LeRobotDataset, LanceDataset)):
        return None
    if getattr(dataset_obj, "root_is_remote", False):
        return None
    root = dataset_obj.root
    if not isinstance(root, Path):
        return None
    return root.resolve() / ANNOTATIONS_DIRNAME


def _resolve_output_dir(arg: Path | None) -> Path:
    """Pick a stable runtime dir so LanceDataset MP4 caches survive restarts."""
    if arg is None:
        return Path(tempfile.mkdtemp(prefix="scribe_lance_"))
    return Path(arg)


def main():
    parser = argparse.ArgumentParser(description="Scribe — LeRobot Dataset Visualizer & Annotator")

    parser.add_argument(
        "--repo-id",
        type=str,
        default=None,
        help="Display id for the local dataset, `namespace/name` (defaults to `local/<root dir name>`).",
    )
    parser.add_argument(
        "--root",
        type=Path,
        default=None,
        help="Local dataset root: a LeRobot v2.1 directory, a single `.lance`, or a directory of `episode_*.lance`.",
    )
    parser.add_argument(
        "--bos-prefix",
        type=str,
        default=None,
        help=(
            "BOS / S3 URI prefix to browse on the landing page (e.g. "
            "`bos://srgdata/robot/lance_qz_training_data/`). Mutually exclusive "
            "with `--root` / `--repo-id`. AWS_* env vars must be set."
        ),
    )
    parser.add_argument(
        "--autosave-interval-s",
        type=int,
        default=DEFAULT_AUTOSAVE_INTERVAL_S,
        help="Seconds between background BOS annotation pushes (landing mode only).",
    )
    parser.add_argument(
        "--episodes",
        type=int,
        nargs="*",
        default=None,
        help="Episode indices to visualize (e.g. `0 1 5 6` to load episodes of index 0, 1, 5 and 6). By default loads all episodes.",
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=None,
        help="Directory path to write html files and kickoff a web server. By default write them to a temp directory.",
    )
    parser.add_argument(
        "--serve",
        type=int,
        default=1,
        help="Launch web server.",
    )
    parser.add_argument(
        "--host",
        type=str,
        default="127.0.0.1",
        help="Web host used by the http server.",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=9090,
        help="Web port used by the http server.",
    )
    parser.add_argument(
        "--force-override",
        type=int,
        default=0,
        help="Delete the output directory if it exists already.",
    )

    parser.add_argument(
        "--tolerance-s",
        type=float,
        default=1e-4,
        help=(
            "Tolerance in seconds used to ensure data timestamps respect the dataset fps value"
            "This is argument passed to the constructor of LeRobotDataset and maps to its tolerance_s constructor argument"
            "If not given, defaults to 1e-4."
        ),
    )
    parser.add_argument(
        "--3darm",
        dest="arm3d",
        type=str,
        default="true",
        help="Enable 3D arm visualization (true/false).",
    )
    parser.add_argument(
        "--robot",
        dest="robot_model",
        type=str,
        default=os.environ.get("ROBOT_MODEL", "auto"),
        choices=["auto", "sbs1", "marvin"],
        help="3D URDF robot model (auto | sbs1 | marvin).",
    )

    args = parser.parse_args()
    init_logging()
    bos_prefix = args.bos_prefix
    repo_id = args.repo_id
    root = args.root
    enable_3darm = _parse_bool_flag(args.arm3d, "--3darm")

    if bos_prefix is not None:
        if not is_remote_uri(bos_prefix):
            raise SystemExit(f"--bos-prefix must be a bos:// or s3:// URI, got {bos_prefix!r}")
        if root is not None or repo_id is not None:
            raise SystemExit("--bos-prefix is mutually exclusive with --root / --repo-id")
    elif root is None:
        raise SystemExit("pass either --root <local dataset> or --bos-prefix <bos://...>")
    elif repo_id is None:
        repo_id = "local"

    output_dir = _resolve_output_dir(args.output_dir)
    runtime_dir = output_dir / "lance_runtime"

    sync: BosSync | None = None
    auto_saver: AutoSaver | None = None
    initial_repo_id: str | None = None

    if bos_prefix is not None:
        sync = BosSync(local_cache_root=output_dir / "bos_annotation_cache")
        lru_size = int(os.environ.get("SCRIBE_DATASET_LRU", DEFAULT_LRU_SIZE))
        registry = DatasetRegistry(runtime_dir=runtime_dir, sync=sync, max_size=lru_size)
        auto_saver = AutoSaver(sync, interval_s=args.autosave_interval_s)
        auto_saver.start()
        logging.info(
            "Scribe landing mode: prefix=%s, runtime_dir=%s, lru=%d, autosave=%ds",
            bos_prefix,
            runtime_dir,
            lru_size,
            args.autosave_interval_s,
        )
    else:
        registry = DatasetRegistry(runtime_dir=runtime_dir, sync=None)
        if repo_id:
            if "/" not in repo_id:
                root_name = root.name if root is not None else repo_id
                if root_name.endswith(".lance"):
                    root_name = root_name[: -len(".lance")]
                normalized_repo_id = f"local/{root_name}"
                logging.info(
                    "repo-id '%s' does not include namespace/name, normalized to '%s'",
                    repo_id,
                    normalized_repo_id,
                )
                repo_id = normalized_repo_id

            if is_lance_root(root):
                logging.info("detected lance root at %s; using runtime dir %s", root, runtime_dir)
                dataset = LanceDataset(repo_id=repo_id, root=root, runtime_dir=runtime_dir)
                if _env_bool("LANCE_PREENCODE_ALL", False):

                    def _bg_encode():
                        for ep_i in range(dataset.num_episodes):
                            try:
                                dataset._preload_videos(ep_i)
                            except Exception:
                                logging.warning(
                                    "background video materialization failed ep=%d",
                                    ep_i,
                                    exc_info=True,
                                )
                        logging.info(
                            "background video materialization complete (%d episodes)",
                            dataset.num_episodes,
                        )

                    threading.Thread(target=_bg_encode, daemon=True).start()
                else:
                    logging.info("Lance full-dataset video pre-materialization disabled (LANCE_PREENCODE_ALL=false)")
            else:
                # LeRobotDataset silently falls back to downloading from the HF Hub
                # when local metadata is missing; fail fast with a clear message.
                if not (root / "meta" / "info.json").is_file():
                    raise SystemExit(
                        f"--root {root}: not a dataset. Expected a `.lance` directory, a directory of "
                        "`episode_*.lance`, or a LeRobot v2.1 directory (with meta/info.json)."
                    )
                dataset = LeRobotDataset(repo_id, root=root, tolerance_s=args.tolerance_s)
            ns, name = split_repo_id(dataset.repo_id)
            registry.pin(
                ns=ns,
                name=name,
                obj=dataset,
                annotation_dir=_annotation_dir_for_local_dataset(dataset),
            )
            initial_repo_id = dataset.repo_id

    visualize_dataset_html(
        registry=registry,
        episodes=args.episodes,
        output_dir=output_dir,
        serve=bool(args.serve),
        host=args.host,
        port=args.port,
        force_override=bool(args.force_override),
        enable_3darm=enable_3darm,
        robot_model=args.robot_model,
        initial_repo_id=initial_repo_id,
        bos_prefix=bos_prefix,
        sync=sync,
        auto_saver=auto_saver,
    )


if __name__ == "__main__":
    main()
