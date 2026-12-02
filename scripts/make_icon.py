"""生成程序图标 src/goofish_bridge/static/app.ico：深色圆角底加黄色对话气泡，气泡内三个点表示“正在回复”。

用法：.venv/Scripts/python.exe scripts/make_icon.py
EXE 文件、任务栏、托盘都用这个图标；界面左上角 Logo 是 index.html 里同样图形的内联 SVG，改图形时两处同步。
避开闲鱼官方图标（黄色底、鱼形字标）：底色用深色，黄色只用在气泡上，不用鱼形和“闲”字（2026-11-26 用户要求）。
"""

from __future__ import annotations

import sys
from pathlib import Path

from PIL import Image, ImageDraw

try:
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
except (AttributeError, OSError):
    pass

ROOT = Path(__file__).resolve().parents[1]
ICON = ROOT / "src/goofish_bridge/static/app.ico"
SIZE = 1024
INK, YELLOW = (23, 25, 28, 255), (255, 217, 26, 255)
ICO_SIZES = [(s, s) for s in (16, 20, 24, 32, 40, 48, 64, 128, 256)]


def draw() -> Image.Image:
    image = Image.new("RGBA", (SIZE, SIZE), (0, 0, 0, 0))
    canvas = ImageDraw.Draw(image)
    canvas.rounded_rectangle((32, 32, 992, 992), radius=220, fill=INK)
    canvas.rounded_rectangle((170, 230, 854, 700), radius=197, fill=YELLOW)
    canvas.polygon([(260, 660), (420, 660), (230, 820)], fill=YELLOW)
    for cx in (342, 512, 682):
        canvas.ellipse((cx - 62, 403, cx + 62, 527), fill=INK)
    return image


def main() -> int:
    draw().save(ICON, sizes=ICO_SIZES)
    print(f"已生成 {ICON}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
