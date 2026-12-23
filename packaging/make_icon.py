"""生成 FirmwareManager 应用图标（PNG + 多尺寸 .ico）。

图标是**代码画出来的**（Pillow），不依赖外部图片资源 —— 换配色/形状改几个常量
重跑即可，产物一并入库，打包与运行时都用同一份 ``gui/resources/app.ico``。

设计：圆角方形蓝→青渐变底 + 中央深色芯片（四边金色引脚）+ 芯片内向上箭头，
寓意"服务器板卡固件升级"。渲染时按 2x 超采样再缩到目标尺寸，边缘更干净。

重跑：``python packaging/make_icon.py``（在项目根或 packaging 目录均可）。
"""

from __future__ import annotations

from pathlib import Path

from PIL import Image, ImageDraw

# ---- 配色（RGB）----
_TOP = (30, 58, 138)  # 渐变顶：深蓝
_BOTTOM = (13, 148, 136)  # 渐变底：青
_CHIP = (15, 23, 42)  # 芯片主体：近黑深蓝
_CHIP_EDGE = (51, 65, 85)  # 芯片描边
_PIN = (245, 197, 66)  # 引脚：金
_ARROW = (34, 211, 238)  # 箭头：亮青

_N = 1024  # 目标画布边长
_SS = 2  # 超采样倍数（抗锯齿）
_SIZE = _N * _SS


def _lerp(a: tuple[int, int, int], b: tuple[int, int, int], t: float) -> tuple[int, int, int]:
    return tuple(round(a[i] + (b[i] - a[i]) * t) for i in range(3))  # type: ignore[return-value]


def _rounded_mask(size: int, radius: float) -> Image.Image:
    """整块圆角方形的 alpha 蒙版（radius 为 0..1 的边长比例）。"""
    m = Image.new("L", (size, size), 0)
    d = ImageDraw.Draw(m)
    d.rounded_rectangle([0, 0, size - 1, size - 1], radius=radius * size, fill=255)
    return m


def render() -> Image.Image:
    s = _SIZE

    # 1) 垂直渐变底
    grad = Image.new("RGB", (s, s))
    gp = grad.load()
    for y in range(s):
        color = _lerp(_TOP, _BOTTOM, y / (s - 1))
        for x in range(s):
            gp[x, y] = color

    # 2) 裁成圆角方形（带一点内缩的描边高光）
    radius = 0.225
    canvas = Image.new("RGBA", (s, s), (0, 0, 0, 0))
    canvas.paste(grad, (0, 0), _rounded_mask(s, radius))
    edge = ImageDraw.Draw(canvas)
    inset = s * 0.012
    edge.rounded_rectangle(
        [inset, inset, s - 1 - inset, s - 1 - inset],
        radius=radius * s,
        outline=(255, 255, 255, 40),
        width=int(s * 0.006),
    )

    draw = ImageDraw.Draw(canvas)

    # 3) 中央芯片
    chip_side = s * 0.52
    cx, cy = s / 2, s / 2
    cl, ct = cx - chip_side / 2, cy - chip_side / 2
    cr, cb = cx + chip_side / 2, cy + chip_side / 2
    chip_r = s * 0.05

    # 4) 引脚（先画，压在芯片下面露出四边）
    pin_len = s * 0.075
    pin_w = s * 0.042
    pin_gap = s * 0.085
    n_pins = 6
    span = (n_pins - 1) * pin_gap
    start = cx - span / 2
    for i in range(n_pins):
        p = start + i * pin_gap
        # 上 / 下
        draw.rounded_rectangle(
            [p - pin_w / 2, ct - pin_len, p + pin_w / 2, ct + chip_r], radius=pin_w / 2, fill=_PIN
        )
        draw.rounded_rectangle(
            [p - pin_w / 2, cb - chip_r, p + pin_w / 2, cb + pin_len], radius=pin_w / 2, fill=_PIN
        )
        # 左 / 右
        qy = cy - span / 2 + i * pin_gap
        draw.rounded_rectangle(
            [cl - pin_len, qy - pin_w / 2, cl + chip_r, qy + pin_w / 2], radius=pin_w / 2, fill=_PIN
        )
        draw.rounded_rectangle(
            [cr - chip_r, qy - pin_w / 2, cr + pin_len, qy + pin_w / 2], radius=pin_w / 2, fill=_PIN
        )

    # 5) 芯片主体
    draw.rounded_rectangle(
        [cl, ct, cr, cb], radius=chip_r, fill=_CHIP, outline=_CHIP_EDGE, width=int(s * 0.006)
    )

    # 6) 向上箭头（芯片内）
    aw = chip_side * 0.62  # 箭头整体高
    ah = chip_side * 0.60  # 箭头整体宽
    top_y = cy - aw / 2
    mid_y = cy - aw / 2 + aw * 0.46  # 头部与杆交界
    bot_y = cy + aw / 2
    head_half = ah / 2
    shaft_half = ah * 0.20
    arrow = [
        (cx, top_y),  # 顶尖
        (cx + head_half, mid_y),  # 头右
        (cx + shaft_half, mid_y),  # 杆右上
        (cx + shaft_half, bot_y),  # 杆右下
        (cx - shaft_half, bot_y),  # 杆左下
        (cx - shaft_half, mid_y),  # 杆左上
        (cx - head_half, mid_y),  # 头左
    ]
    draw.polygon(arrow, fill=_ARROW)

    # 缩到目标尺寸（抗锯齿）
    return canvas.resize((_N, _N), Image.LANCZOS)


def main() -> None:
    here = Path(__file__).resolve().parent
    resources = here.parent / "gui" / "resources"
    resources.mkdir(parents=True, exist_ok=True)

    icon = render()
    icon.save(resources / "app.png")

    sizes = [(16, 16), (24, 24), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)]
    icon.save(resources / "app.ico", sizes=sizes)

    print(f"已生成：{resources / 'app.png'}")
    print(f"已生成：{resources / 'app.ico'}（含 16/24/32/48/64/128/256）")


if __name__ == "__main__":
    main()
