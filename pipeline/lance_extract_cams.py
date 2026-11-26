#!/usr/bin/env python
"""从合并 lance 取某 episode 的三路相机，各自 copy-remux 成 MP4。

用法: python lance_extract_cams.py <lance_path> <episode_index> <out_dir>
依赖: pylance(带 blob/take_blobs 支持) + ffmpeg。用 Scribe 根环境跑。
"""
import sys
import subprocess
from pathlib import Path

import lance
import numpy as np

CAMS = {
    "left_wrist": "observation_images_cam_left_wrist",
    "env": "observation_images_cam_env",
    "right_wrist": "observation_images_cam_right_wrist",
}
FPS = 30


def remux(h264_bytes: bytes, out: Path) -> None:
    """优先 copy remux；失败回退 intra encode。"""
    base = ["ffmpeg", "-y", "-r", str(FPS), "-f", "h264", "-i", "pipe:0"]
    copy = base + ["-c:v", "copy", str(out)]
    r = subprocess.run(copy, input=h264_bytes, capture_output=True)
    if r.returncode == 0 and out.exists() and out.stat().st_size > 0:
        print(f"    copy-remux ok -> {out.name} ({out.stat().st_size/1e6:.2f} MB)")
        return
    enc = base + ["-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", str(out)]
    r2 = subprocess.run(enc, input=h264_bytes, capture_output=True)
    if r2.returncode != 0:
        sys.stderr.write(r2.stderr.decode()[-1500:])
        raise SystemExit(f"ffmpeg failed for {out}")
    print(f"    reencode ok -> {out.name} ({out.stat().st_size/1e6:.2f} MB)")


def main() -> None:
    ds_path, ep, out_dir = sys.argv[1], int(sys.argv[2]), Path(sys.argv[3])
    out_dir.mkdir(parents=True, exist_ok=True)
    ds = lance.dataset(ds_path)

    epi = ds.to_table(columns=["episode_index"]).column("episode_index").to_numpy()
    rows = np.where(epi == ep)[0]
    print(f"episode {ep}: {len(rows)} rows  (global {rows[0]}..{rows[-1]})")

    for name, col in CAMS.items():
        gi_col = f"{col}_gop_index"
        gop = ds.take(rows.tolist(), columns=[gi_col]).column(gi_col).to_numpy()
        # 每个唯一 GOP 的首次出现全局行号，按 gop_index 升序
        first = {}
        for gi, r in zip(gop, rows):
            gi = int(gi)
            if gi not in first:
                first[gi] = int(r)
        order = sorted(first)
        idx = [first[g] for g in order]
        blobs = ds.take_blobs(col, indices=idx)
        data = b"".join(b.read() for b in blobs)
        print(f"  {name}: {len(order)} GOPs, {len(data)/1e6:.2f} MB h264")
        remux(data, out_dir / f"{name}.mp4")


if __name__ == "__main__":
    main()
