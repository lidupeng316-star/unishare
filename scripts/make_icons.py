#!/usr/bin/env python3
"""生成全部图标文件（PNG/ICO）。

图标为生成产物，不进 git 仓库；CI 构建与 Docker 镜像构建时运行本脚本生成。
依赖 Pillow。用法：python scripts/make_icons.py
"""
import os

from PIL import Image, ImageDraw

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

BG = (13, 17, 23, 255)        # 深色底
BAR = (56, 189, 248, 255)     # 天蓝柱
LINE = (250, 204, 21, 255)    # 黄色折线


def draw(size: int, maskable: bool = False) -> Image.Image:
    """深色圆角底 + 四根递增柱 + 黄色折线（四分位意象）。"""
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    pad = 0 if maskable else int(size * 0.04)
    radius = 0 if maskable else int(size * 0.20)
    d.rounded_rectangle([pad, pad, size - pad - 1, size - pad - 1],
                        radius=radius, fill=BG)
    # 四根柱
    base = size * 0.78
    heights = [0.22, 0.34, 0.46, 0.58]
    bw = size * 0.11
    gap = size * 0.07
    x0 = size * 0.5 - (4 * bw + 3 * gap) / 2
    tops = []
    for i, h in enumerate(heights):
        x = x0 + i * (bw + gap)
        top = base - size * h
        d.rounded_rectangle([x, top, x + bw, base],
                            radius=int(bw * 0.25), fill=BAR)
        tops.append((x + bw / 2, top - size * 0.05))
    d.line(tops, fill=LINE, width=max(2, int(size * 0.035)), joint="curve")
    for cx, cy in tops:
        r = max(2, int(size * 0.032))
        d.ellipse([cx - r, cy - r, cx + r, cy + r], fill=LINE)
    return img


def save(img: Image.Image, rel: str) -> None:
    path = os.path.join(ROOT, rel)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    img.save(path)
    print("wrote", rel)


def main() -> None:
    for s in (192, 256, 384, 512):
        save(draw(s), f"assets/icons/icon-{s}.png")
    for s in (192, 512):
        save(draw(s, maskable=True), f"assets/icons/maskable-{s}.png")
    save(draw(256), "assets/unishare-256.png")
    save(draw(192), "android/app/src/main/res/mipmap-xxxhdpi/ic_launcher.png")
    save(draw(192, maskable=True),
         "android/app/src/main/res/mipmap-xxxhdpi/ic_launcher_round.png")
    ico = os.path.join(ROOT, "assets/unishare.ico")
    draw(256).save(ico, sizes=[(16, 16), (24, 24), (32, 32), (48, 48),
                               (64, 64), (128, 128), (256, 256)])
    print("wrote assets/unishare.ico")


if __name__ == "__main__":
    main()
