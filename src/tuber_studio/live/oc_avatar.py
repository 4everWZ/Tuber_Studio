"""Approved Aqua OC portrait cutout, lip-sync & blink frame generator and cache."""

from __future__ import annotations

import hashlib
import io
import math
import os
import re
import tempfile
from collections import deque
from pathlib import Path
from typing import Any, Literal
from urllib.parse import quote

from PIL import Image, ImageChops, ImageDraw, ImageFilter

from ..infra.media.creative_space import budget
from ..persona.characters.references import resolve_reference

OcVariant = Literal["mature", "q"]
OcState = Literal["idle", "talking", "blink"]

VALID_VARIANTS: tuple[OcVariant, ...] = ("mature", "q")
VALID_STATES: tuple[OcState, ...] = ("idle", "talking", "blink")
PREFIX = "/media/oc"
MAX_PORTRAIT_BYTES = 16 * 1024 * 1024
MAX_MODEL_3D_BYTES = 64 * 1024 * 1024

_SAFE_CHARACTER_ID = re.compile(r"^[a-zA-Z0-9_-]{1,64}$")

_APPROVED_PORTRAITS: dict[OcVariant, str] = {
    "mature": "大肥鱼-动漫通话头像.png",
    "q": "大肥鱼-Q版通话头像.png",
}

_APPROVED_SHA256: dict[OcVariant, str] = {
    "mature": "682c1fddb63335e49983f35731b9a35e4b2a18a5277fc2db677c15e54446985f",
    "q": "3c3b3cbf6cff675061a9b9a15635562e7f22d02daf23ad8f50d84b7f963bdd1a",
}

# Exact portrait coordinates in the 640x720 reference frame from tools/build_oc_avatar_rigs.py.
_GEOMETRY: dict[OcVariant, dict[str, Any]] = {
    "mature": {
        "mouth": [(306, 413), (330, 415), (360, 410), (363, 419), (336, 427), (307, 424)],
        "open_box": (309, 415, 360, 439),
        "eyes": [
            (
                [
                    (216, 342),
                    (226, 336),
                    (232, 325),
                    (242, 320),
                    (265, 317),
                    (283, 321),
                    (296, 335),
                    (294, 347),
                    (287, 355),
                    (260, 361),
                    (244, 358),
                    (232, 350),
                    (227, 347),
                ],
                [
                    (247, 330),
                    (259, 324),
                    (274, 324),
                    (286, 331),
                    (289, 341),
                    (285, 353),
                    (265, 357),
                    (253, 354),
                    (247, 343),
                ],
                [(226, 343), (240, 349), (255, 352), (274, 350), (287, 345), (294, 338)],
            ),
            (
                [
                    (360, 332),
                    (368, 320),
                    (380, 313),
                    (404, 309),
                    (415, 310),
                    (431, 320),
                    (448, 326),
                    (434, 334),
                    (426, 346),
                    (407, 354),
                    (381, 354),
                    (369, 348),
                ],
                [
                    (369, 326),
                    (380, 318),
                    (399, 317),
                    (408, 322),
                    (410, 332),
                    (406, 345),
                    (399, 351),
                    (376, 351),
                    (369, 343),
                ],
                [(363, 335), (373, 341), (387, 345), (403, 344), (418, 339), (431, 330)],
            ),
        ],
        "fringe": [
            (273, 158),
            (305, 132),
            (330, 155),
            (351, 207),
            (355, 261),
            (350, 299),
            (330, 333),
            (344, 349),
            (329, 345),
            (306, 353),
            (319, 340),
            (290, 307),
            (275, 262),
        ],
    },
    "q": {
        "mouth": [(306, 455), (328, 459), (350, 454), (351, 464), (332, 470), (307, 466)],
        "open_box": (308, 459, 348, 486),
        "eyes": [
            (
                [
                    (184, 395),
                    (195, 390),
                    (202, 372),
                    (213, 363),
                    (221, 353),
                    (228, 358),
                    (248, 350),
                    (266, 353),
                    (280, 363),
                    (286, 378),
                    (290, 400),
                    (285, 420),
                    (274, 430),
                    (246, 434),
                    (227, 429),
                    (214, 424),
                    (201, 415),
                    (194, 403),
                ],
                [
                    (228, 388),
                    (234, 374),
                    (246, 366),
                    (262, 365),
                    (275, 371),
                    (283, 383),
                    (288, 398),
                    (284, 416),
                    (275, 428),
                    (252, 431),
                    (237, 425),
                    (229, 412),
                ],
                [(191, 398), (204, 406), (222, 412), (242, 415), (263, 414), (279, 408), (286, 400)],
            ),
            (
                [
                    (360, 375),
                    (369, 361),
                    (385, 350),
                    (404, 347),
                    (416, 347),
                    (424, 343),
                    (431, 353),
                    (444, 357),
                    (453, 370),
                    (458, 384),
                    (465, 388),
                    (456, 397),
                    (451, 412),
                    (437, 423),
                    (413, 431),
                    (386, 429),
                    (373, 421),
                    (367, 410),
                ],
                [
                    (369, 385),
                    (375, 371),
                    (389, 362),
                    (403, 361),
                    (416, 365),
                    (425, 380),
                    (428, 398),
                    (423, 415),
                    (413, 426),
                    (393, 429),
                    (377, 422),
                    (369, 411),
                ],
                [(367, 395), (376, 404), (393, 409), (412, 410), (431, 405), (447, 397), (454, 389)],
            ),
        ],
        "fringe": [
            (258, 192),
            (303, 159),
            (349, 163),
            (369, 199),
            (380, 249),
            (378, 304),
            (369, 367),
            (360, 385),
            (337, 381),
            (345, 397),
            (328, 391),
            (310, 397),
            (320, 385),
            (295, 364),
            (270, 328),
            (252, 290),
        ],
    },
}


def _validate_character_id(character_id: str) -> str:
    if not isinstance(character_id, str) or not _SAFE_CHARACTER_ID.fullmatch(character_id):
        raise ValueError("OC 角色标识无效")
    return character_id


def _normalize_variant(variant: str) -> OcVariant:
    if variant not in VALID_VARIANTS:
        raise ValueError("仅支持 mature 或 q 版本 OC 形象")
    return variant  # type: ignore[return-value]


def _normalize_state(state: str) -> OcState:
    if state not in VALID_STATES:
        raise ValueError("未知 OC 状态，仅支持 idle、talking 或 blink")
    return state  # type: ignore[return-value]


def _assert_contained_regular(path: Path, root: Path, label: str) -> Path:
    if root.is_symlink() or path.is_symlink():
        raise ValueError(f"{label}不允许使用符号链接")
    resolved_root = root.resolve()
    resolved_path = path.resolve()
    if not resolved_path.is_relative_to(resolved_root):
        raise ValueError(f"{label}路径越界")
    return resolved_path


def _ensure_safe_dir(path: Path, root: Path, label: str) -> Path:
    if root.is_symlink():
        raise ValueError(f"{label}根目录不允许使用符号链接")
    resolved_root = root.resolve()
    current = root
    for part in path.relative_to(root).parts:
        current = current / part
        if current.is_symlink():
            raise ValueError(f"{label}目录不允许使用符号链接")
    path.mkdir(parents=True, exist_ok=True)
    resolved = path.resolve()
    if not resolved.is_relative_to(resolved_root):
        raise ValueError(f"{label}目录路径越界")
    return resolved


def _scale_points(points: list[tuple[int, int]], w: int, h: int) -> list[tuple[float, float]]:
    sx, sy = w / 640.0, h / 720.0
    return [(min(w - 1.0, max(0.0, x * sx)), min(h - 1.0, max(0.0, y * sy))) for x, y in points]


def _extract_cutout(image: Image.Image) -> Image.Image:
    """Remove uniform studio backdrop via border & pocket flood-fill with soft edge feathering."""
    rgba = image.convert("RGBA")
    w, h = rgba.size
    if w < 16 or h < 16:
        return rgba

    # Respect images that already carry meaningful corner transparency.
    corners = (
        rgba.getpixel((0, 0))[3],
        rgba.getpixel((w - 1, 0))[3],
        rgba.getpixel((0, h - 1))[3],
        rgba.getpixel((w - 1, h - 1))[3],
    )
    if any(a < 250 for a in corners):
        return rgba

    raw = rgba.convert("RGB").tobytes()
    step = max(1, min(4, w // 32))
    border_r, border_g, border_b = [], [], []
    for x in range(0, w, step):
        for y in (0, h - 1):
            idx = (y * w + x) * 3
            border_r.append(raw[idx])
            border_g.append(raw[idx + 1])
            border_b.append(raw[idx + 2])
    for y in range(0, h, step):
        for x in (0, w - 1):
            idx = (y * w + x) * 3
            border_r.append(raw[idx])
            border_g.append(raw[idx + 1])
            border_b.append(raw[idx + 2])

    bg_r = sum(border_r) // len(border_r)
    bg_g = sum(border_g) // len(border_g)
    bg_b = sum(border_b) // len(border_b)

    total = w * h
    bg_mask = bytearray(total)
    visited = bytearray(total)
    queue: deque[int] = deque()

    def dist2(idx3: int) -> int:
        dr = raw[idx3] - bg_r
        dg = raw[idx3 + 1] - bg_g
        db = raw[idx3 + 2] - bg_b
        return dr * dr + dg * dg + db * db

    t_fill = 26 * 26
    t_seed = 12 * 12

    for x in range(w):
        for pos in (x, (h - 1) * w + x):
            if not visited[pos] and dist2(pos * 3) <= t_fill:
                visited[pos] = 1
                queue.append(pos)
    for y in range(1, h - 1):
        for pos in (y * w, y * w + w - 1):
            if not visited[pos] and dist2(pos * 3) <= t_fill:
                visited[pos] = 1
                queue.append(pos)

    if w >= 64 and h >= 64:
        cx0, cy0, cx1, cy1 = int(w * 0.34), int(h * 0.35), int(w * 0.66), int(h * 0.90)
        for y in range(h):
            row = y * w
            in_core_y = cy0 <= y <= cy1
            for x in range(w):
                if in_core_y and cx0 <= x <= cx1:
                    continue
                pos = row + x
                if not visited[pos] and dist2(pos * 3) <= t_seed:
                    visited[pos] = 1
                    queue.append(pos)

    while queue:
        pos = queue.popleft()
        bg_mask[pos] = 255
        x = pos % w
        y = pos // w
        if x > 0:
            nxt = pos - 1
            if not visited[nxt] and dist2(nxt * 3) <= t_fill:
                visited[nxt] = 1
                queue.append(nxt)
        if x + 1 < w:
            nxt = pos + 1
            if not visited[nxt] and dist2(nxt * 3) <= t_fill:
                visited[nxt] = 1
                queue.append(nxt)
        if y > 0:
            nxt = pos - w
            if not visited[nxt] and dist2(nxt * 3) <= t_fill:
                visited[nxt] = 1
                queue.append(nxt)
        if y + 1 < h:
            nxt = pos + w
            if not visited[nxt] and dist2(nxt * 3) <= t_fill:
                visited[nxt] = 1
                queue.append(nxt)

    fg = Image.frombytes("L", (w, h), bytes(255 - b for b in bg_mask))
    eroded = fg.filter(ImageFilter.MinFilter(3))
    feathered = eroded.filter(ImageFilter.GaussianBlur(1.0))
    rgba.putalpha(ImageChops.darker(fg, feathered))
    return rgba


def _sample_skin_color(rgba: Image.Image, box: tuple[float, float, float, float]) -> tuple[int, int, int]:
    w, h = rgba.size
    x0 = max(0, min(w - 1, int(box[0])))
    y0 = max(0, min(h - 1, int(box[1])))
    x1 = max(x0 + 1, min(w, int(box[2])))
    y1 = max(y0 + 1, min(h, int(box[3])))
    pad = max(6, (x1 - x0) // 2)
    px = rgba.load()
    rs: list[int] = []
    gs: list[int] = []
    bs: list[int] = []
    for y in range(max(0, y0 - pad), min(h, y1 + pad)):
        for x in range(max(0, x0 - pad), min(w, x1 + pad)):
            if x0 <= x <= x1 and y0 <= y <= y1:
                continue
            r, g, b, a = px[x, y]
            if a > 200 and r > 215 and r > g + 5 and g > b - 8:
                rs.append(r)
                gs.append(g)
                bs.append(b)
    if not rs:
        return (255, 236, 229)
    rs.sort()
    gs.sort()
    bs.sort()
    mid = len(rs) // 2
    return (rs[mid], gs[mid], bs[mid])


def _render_talking(idle: Image.Image, spec: dict[str, Any]) -> Image.Image:
    w, h = idle.size
    sx, sy = w / 640.0, h / 720.0
    if w < 48 or h < 48:
        return idle.copy()

    left, top, right, bottom = spec["open_box"]
    box = (left * sx, top * sy, right * sx, bottom * sy)
    bw = box[2] - box[0]
    bh = box[3] - box[1]
    if bw < 4 or bh < 4:
        return idle.copy()

    skin_rgb = _sample_skin_color(idle, box)
    mouth_pts = _scale_points(spec["mouth"], w, h)

    erase_mask = Image.new("L", (w, h), 0)
    ImageDraw.Draw(erase_mask).polygon(mouth_pts, fill=255)
    erase_mask = erase_mask.filter(ImageFilter.GaussianBlur(max(1.5, 3.0 * sx)))
    out = idle.copy()
    out.paste(Image.new("RGBA", (w, h), (*skin_rgb, 255)), mask=erase_mask)

    ss = 3
    layer = Image.new("RGBA", (w * ss, h * ss), (0, 0, 0, 0))
    bx0, by0, bx1, by1 = [v * ss for v in box]
    sbw = bx1 - bx0
    sbh = by1 - by0
    cx = (bx0 + bx1) / 2.0
    top_y = by0 + sbh * 0.14
    bot_y = by1 - sbh * 0.04

    steps = 16
    m_pts: list[tuple[float, float]] = []
    for i in range(steps + 1):
        u = i / steps
        x = bx0 + sbw * 0.08 + sbw * 0.84 * u
        y = top_y + sbh * 0.10 * math.sin(math.pi * u)
        m_pts.append((x, y))
    for i in range(steps + 1):
        u = 1.0 - (i / steps)
        x = bx0 + sbw * 0.08 + sbw * 0.84 * u
        y = top_y + (bot_y - top_y) * (math.sin(math.pi * u) ** 0.72)
        m_pts.append((x, y))

    m_mask = Image.new("L", (w * ss, h * ss), 0)
    ImageDraw.Draw(m_mask).polygon(m_pts, fill=255)

    interior = Image.new("RGBA", (w * ss, h * ss), (126, 46, 58, 255))
    idraw = ImageDraw.Draw(interior)
    idraw.ellipse(
        (
            cx - sbw * 0.30,
            top_y + (bot_y - top_y) * 0.42,
            cx + sbw * 0.30,
            bot_y + sbh * 0.30,
        ),
        fill=(224, 128, 134, 255),
    )
    idraw.rectangle(
        (bx0, top_y - sbh * 0.05, bx1, top_y + (bot_y - top_y) * 0.25),
        fill=(252, 245, 246, 255),
    )
    layer.paste(interior, mask=m_mask)

    draw = ImageDraw.Draw(layer)
    draw.line(m_pts[: steps + 1], fill=(138, 66, 70, 255), width=max(2, int(2.6 * sx * ss)), joint="curve")
    if len(m_pts) > steps + 8:
        draw.line(
            m_pts[steps + 4 : -4],
            fill=(164, 92, 96, 160),
            width=max(1, int(1.4 * sx * ss)),
            joint="curve",
        )

    out = Image.alpha_composite(out, layer.resize((w, h), Image.Resampling.LANCZOS))
    out.putalpha(idle.getchannel("A"))
    return out


def _render_blink(idle: Image.Image, spec: dict[str, Any]) -> Image.Image:
    w, h = idle.size
    sx = w / 640.0
    if w < 48 or h < 48:
        return idle.copy()

    out = idle.copy()
    fringe_mask = Image.new("L", (w, h), 0)
    ImageDraw.Draw(fringe_mask).polygon(_scale_points(spec["fringe"], w, h), fill=255)
    fringe_mask = fringe_mask.filter(ImageFilter.GaussianBlur(max(0.5, 0.8 * sx)))
    fringe_layer = idle.copy()
    fringe_layer.putalpha(fringe_mask)

    px = idle.load()
    for eye_idx, (outline_pts, iris_pts, lid_pts) in enumerate(spec["eyes"]):
        s_out = _scale_points(outline_pts, w, h)
        s_iris = _scale_points(iris_pts, w, h)
        s_lid = _scale_points(lid_pts, w, h)
        xs = [p[0] for p in s_out]
        ys = [p[1] for p in s_out]
        ix0 = min(p[0] for p in s_iris)
        ix1 = max(p[0] for p in s_iris)
        skin_rgb = _sample_skin_color(idle, (min(xs), min(ys), max(xs), max(ys)))

        eye_mask = Image.new("L", (w, h), 0)
        ImageDraw.Draw(eye_mask).polygon(s_out, fill=255)
        eye_mask = eye_mask.filter(ImageFilter.GaussianBlur(max(0.8, 1.4 * sx)))
        em_px = eye_mask.load()
        for y in range(max(0, int(min(ys)) - 4), min(h, int(max(ys)) + 5)):
            for x in range(max(0, int(min(xs)) - 4), min(w, int(max(xs)) + 5)):
                if em_px[x, y] > 0:
                    in_outer_side = (x < ix0 - 6 * sx) if eye_idx == 0 else (x > ix1 + 6 * sx)
                    past_lid_tip = (x < s_lid[0][0]) if eye_idx == 0 else (x > s_lid[-1][0])
                    if in_outer_side:
                        r, _g, b, _a = px[x, y]
                        if (b > r + 18 and r < 190) or (past_lid_tip and b > r + 8 and r < 220):
                            em_px[x, y] = 0
        out.paste(Image.new("RGBA", (w, h), (*skin_rgb, 255)), mask=eye_mask)

        ss = 3
        lash_layer = Image.new("RGBA", (w * ss, h * ss), (0, 0, 0, 0))
        ld = ImageDraw.Draw(lash_layer)
        width = max(1.5, 4.2 * sx)
        for i, (pt_a, pt_b) in enumerate(zip(s_lid, s_lid[1:])):
            samples = 24
            for step in range(samples):
                t = step / samples
                x = ss * (pt_a[0] + (pt_b[0] - pt_a[0]) * t)
                y = ss * (pt_a[1] + (pt_b[1] - pt_a[1]) * t)
                phase = (i + t) / (len(s_lid) - 1)
                rad = 0.5 * ss * width * (0.20 + 0.80 * (math.sin(math.pi * phase) ** 0.6))
                ld.ellipse((x - rad, y - rad, x + rad, y + rad), fill=(53, 29, 43, 255))
        out = Image.alpha_composite(out, lash_layer.resize((w, h), Image.Resampling.LANCZOS))

    out = Image.alpha_composite(out, fringe_layer)
    out.putalpha(idle.getchannel("A"))
    return out


def _atomic_save_png(image: Image.Image, target: Path) -> None:
    fd, tmp_name = tempfile.mkstemp(prefix=f".{target.stem}-", suffix=".png", dir=target.parent)
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            image.save(handle, format="PNG")
        os.replace(tmp_path, target)
    finally:
        tmp_path.unlink(missing_ok=True)


class LiveOcAvatar:
    """Resolve, alpha-cutout, animate, and cache approved Aqua OC portraits."""

    def __init__(self, settings, store):
        self.settings = settings
        self.store = store

    def get_variant(self) -> OcVariant:
        raw = self.store.get("live_oc_variant", "mature")
        return raw if raw in VALID_VARIANTS else "mature"  # type: ignore[return-value]

    def set_variant(self, variant: str) -> dict[str, str]:
        normalized = _normalize_variant(variant)
        self.store.set("live_oc_variant", normalized)
        return {"variant": normalized}

    def _locate_source(self, character_id: str, variant: OcVariant) -> tuple[bytes, str, OcVariant]:
        safe_id = _validate_character_id(character_id)
        runtime_dir = self.settings.runtime
        if runtime_dir.is_symlink():
            raise ValueError("运行目录不允许使用符号链接")

        if safe_id == "whale":
            artifacts_dir = runtime_dir / "private-artifacts"
            portrait_path = artifacts_dir / _APPROVED_PORTRAITS[variant]
            if artifacts_dir.is_dir() and not artifacts_dir.is_symlink():
                if portrait_path.is_symlink():
                    raise ValueError("OC 立绘不允许使用符号链接")
                if portrait_path.is_file():
                    resolved = _assert_contained_regular(portrait_path, artifacts_dir, "OC 立绘")
                    with resolved.open("rb") as handle:
                        data = handle.read(MAX_PORTRAIT_BYTES + 1)
                    if len(data) > MAX_PORTRAIT_BYTES:
                        raise ValueError("OC 立绘文件过大")
                    digest = hashlib.sha256(data).hexdigest()
                    geom_variant: OcVariant = (
                        "q" if digest == _APPROVED_SHA256["q"] else "mature" if digest == _APPROVED_SHA256["mature"] else variant
                    )
                    return data, digest, geom_variant

        ref = resolve_reference(self.settings, safe_id, variant)
        geom_variant = (
            "q" if ref.sha256 == _APPROVED_SHA256["q"] else "mature" if ref.sha256 == _APPROVED_SHA256["mature"] else variant
        )
        return ref.data, ref.sha256, geom_variant

    def _has_source(self, character_id: str, variant: OcVariant) -> bool:
        try:
            self._locate_source(character_id, variant)
            return True
        except (OSError, ValueError, FileNotFoundError):
            return False

    def _locate_model_3d(self, character_id: str, variant: OcVariant) -> Path | None:
        safe_id = _validate_character_id(character_id)
        if safe_id != "whale":
            return None
        runtime_dir = self.settings.runtime
        if runtime_dir.is_symlink():
            raise ValueError("运行目录不允许使用符号链接")
        artifacts_dir = runtime_dir / "private-artifacts"
        if artifacts_dir.is_symlink():
            raise ValueError("OC 素材目录不允许使用符号链接")
        oc3d_dir = artifacts_dir / "oc-3d"
        if oc3d_dir.is_symlink():
            raise ValueError("OC 3D 模型目录不允许使用符号链接")
        if not oc3d_dir.is_dir():
            return None
        model_path = oc3d_dir / f"{variant}.glb"
        if model_path.is_symlink():
            raise ValueError("OC 3D 模型不允许使用符号链接")
        if not model_path.is_file():
            return None
        resolved = _assert_contained_regular(model_path, oc3d_dir, "OC 3D 模型")
        if resolved.stat().st_size > MAX_MODEL_3D_BYTES:
            raise ValueError("OC 3D 模型文件过大")
        return resolved

    def _has_model_3d(self, character_id: str, variant: OcVariant) -> bool:
        try:
            return self._locate_model_3d(character_id, variant) is not None
        except (OSError, ValueError):
            return False

    def _ensure_cached(self, character_id: str, variant: OcVariant) -> tuple[Path, str]:
        safe_id = _validate_character_id(character_id)
        data, digest, geom_variant = self._locate_source(safe_id, variant)
        cache_root = self.settings.runtime / "live_oc_cache"
        if cache_root.is_symlink():
            raise ValueError("OC 缓存目录不允许使用符号链接")
        cache_root.mkdir(parents=True, exist_ok=True)
        cache_dir = _ensure_safe_dir(
            cache_root / safe_id / digest[:16] / variant,
            cache_root,
            "OC 缓存",
        )
        targets = {state: cache_dir / f"{state}.png" for state in VALID_STATES}
        all_ready = True
        for state, target in targets.items():
            if target.is_symlink():
                raise ValueError("OC 缓存文件不允许使用符号链接")
            if not target.is_file() or target.resolve().parent != cache_dir:
                all_ready = False
        if all_ready:
            return cache_dir, digest

        with Image.open(io.BytesIO(data), formats=("PNG", "JPEG", "WEBP")) as opened:
            opened.load()
            idle = _extract_cutout(opened)

        spec = _GEOMETRY[geom_variant]
        talking = _render_talking(idle, spec)
        blink = _render_blink(idle, spec)
        frames = {"idle": idle, "talking": talking, "blink": blink}
        for state, frame in frames.items():
            target = targets[state]
            if not target.is_file():
                # RGBA bytes plus PNG scan lines and headers.
                peak = frame.width * frame.height * 4 + frame.height + 65536
                with budget(self.store, peak, purpose="avatar"):
                    _atomic_save_png(frame, target)
        return cache_dir, digest

    def projection(self, character_id: str, *, variant_override: str | None = None) -> dict[str, Any]:
        safe_id = _validate_character_id(character_id)
        active = _normalize_variant(variant_override) if variant_override is not None else self.get_variant()
        available_2d = [v for v in VALID_VARIANTS if self._has_source(safe_id, v)]
        available_3d = [v for v in VALID_VARIANTS if self._has_model_3d(safe_id, v)]
        available = [v for v in VALID_VARIANTS if v in available_2d or v in available_3d]
        if not available:
            return {
                "status": "unavailable",
                "variant": active,
                "variants": [],
                "variants_3d": [],
                "renderer": "portrait",
            }
        chosen: OcVariant = active if active in available else available[0]
        quoted_id = quote(safe_id, safe="")

        digest_2d: str | None = None
        if chosen in available_2d:
            try:
                _, digest_2d = self._ensure_cached(safe_id, chosen)
            except (OSError, ValueError):
                digest_2d = None

        has_chosen_3d = chosen in available_3d
        model_digest_3d: str | None = None
        if has_chosen_3d:
            try:
                model_path = self._locate_model_3d(safe_id, chosen)
                if model_path is not None:
                    with model_path.open("rb") as handle:
                        model_digest_3d = hashlib.file_digest(handle, "sha256").hexdigest()
            except (OSError, ValueError):
                has_chosen_3d = False
                model_digest_3d = None

        if digest_2d is None and not has_chosen_3d:
            return {
                "status": "unavailable",
                "variant": active,
                "variants": [],
                "variants_3d": list(available_3d),
                "renderer": "portrait",
            }

        payload: dict[str, Any] = {
            "status": "available",
            "variant": chosen,
            "variants": list(available),
            "variants_3d": list(available_3d),
            "renderer": "glb" if has_chosen_3d else "portrait",
        }
        if digest_2d is not None:
            version_q = f"?v={digest_2d[:12]}"
            payload["idle_url"] = f"{PREFIX}/{quoted_id}/{chosen}/idle.png{version_q}"
            payload["talking_url"] = f"{PREFIX}/{quoted_id}/{chosen}/talking.png{version_q}"
            payload["blink_url"] = f"{PREFIX}/{quoted_id}/{chosen}/blink.png{version_q}"
        if has_chosen_3d and model_digest_3d is not None:
            payload["model_3d_url"] = f"{PREFIX}/{quoted_id}/{chosen}/model.glb?v={model_digest_3d[:12]}"
        return payload

    def file(self, character_id: str, variant: str, state: str) -> Path:
        safe_id = _validate_character_id(character_id)
        norm_variant = _normalize_variant(variant)
        norm_state = _normalize_state(state)
        cache_dir, _ = self._ensure_cached(safe_id, norm_variant)
        path = cache_dir / f"{norm_state}.png"
        return _assert_contained_regular(path, cache_dir, "OC 缓存文件")

    def model_file(self, character_id: str, variant: str) -> Path:
        safe_id = _validate_character_id(character_id)
        norm_variant = _normalize_variant(variant)
        resolved = self._locate_model_3d(safe_id, norm_variant)
        if resolved is None:
            raise FileNotFoundError("OC 3D 模型文件未安装")
        return resolved
