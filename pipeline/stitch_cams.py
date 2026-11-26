#!/usr/bin/env python
"""把三路相机的 RGB(_src) + 深度(_vis) 拼成一个视频：左腕 | env | 右腕。
每路：上 RGB、下深度，带标签。用 VDA 的 pixi 环境跑(有 cv2)。

用法: python stitch_cams.py <depth_dir> <out.mp4> [panel_w] [panel_h]
depth_dir 里需有 {left_wrist,env,right_wrist}_{src,vis}.mp4
"""
import sys
from pathlib import Path

import cv2
import imageio

ORDER = ["left_wrist", "env", "right_wrist"]
LABEL = {"left_wrist": "LEFT wrist", "env": "ENV (mid)", "right_wrist": "RIGHT wrist"}


def main() -> None:
    depth_dir = Path(sys.argv[1])
    out_path = Path(sys.argv[2])
    pw = int(sys.argv[3]) if len(sys.argv) > 3 else 424
    ph = int(sys.argv[4]) if len(sys.argv) > 4 else 240

    caps = {}
    for cam in ORDER:
        caps[(cam, "src")] = cv2.VideoCapture(str(depth_dir / f"{cam}_src.mp4"))
        caps[(cam, "vis")] = cv2.VideoCapture(str(depth_dir / f"{cam}_vis.mp4"))
    for k, c in caps.items():
        if not c.isOpened():
            raise SystemExit(f"cannot open {k}: {depth_dir}/{k[0]}_{k[1]}.mp4")

    n = min(int(c.get(cv2.CAP_PROP_FRAME_COUNT)) for c in caps.values())
    fps = caps[("env", "vis")].get(cv2.CAP_PROP_FPS) or 30
    bar = 22  # label bar height
    panel_h = ph * 2 + bar
    W, H = pw * len(ORDER), panel_h
    out_path.parent.mkdir(parents=True, exist_ok=True)
    # 直接写 H.264(浏览器/Jupyter 可播)；cv2 默认 mp4v 浏览器解不了
    vw = imageio.get_writer(
        str(out_path), fps=fps, codec="libx264", macro_block_size=1,
        ffmpeg_params=["-pix_fmt", "yuv420p", "-crf", "20", "-movflags", "+faststart"],
    )
    print(f"stitching {n} frames -> {out_path}  ({W}x{H} @ {fps:.1f}fps, h264)")

    def cell(cam, kind):
        ok, f = caps[(cam, kind)].read()
        if not ok:
            return None
        return cv2.resize(f, (pw, ph))

    for i in range(n):
        cols = []
        ok = True
        for cam in ORDER:
            src, vis = cell(cam, "src"), cell(cam, "vis")
            if src is None or vis is None:
                ok = False
                break
            col = cv2.vconcat([src, vis])  # RGB 上 / 深度 下
            labeled = cv2.copyMakeBorder(col, bar, 0, 0, 0, cv2.BORDER_CONSTANT, value=(20, 20, 20))
            cv2.putText(labeled, LABEL[cam], (6, 15), cv2.FONT_HERSHEY_SIMPLEX, 0.5, (255, 255, 255), 1, cv2.LINE_AA)
            cols.append(labeled)
        if not ok:
            break
        frame = cv2.hconcat(cols)
        vw.append_data(cv2.cvtColor(frame, cv2.COLOR_BGR2RGB))  # imageio 要 RGB
    vw.close()
    for c in caps.values():
        c.release()
    print(f"done: {out_path} ({out_path.stat().st_size/1e6:.2f} MB)")


if __name__ == "__main__":
    main()
