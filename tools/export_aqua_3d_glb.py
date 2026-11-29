"""Export Blender Aqua OC `.blend` rigs to web-optimized `.glb` assets.

Can be executed either as a standalone Python CLI (spawning Blender in
``--background`` mode) or directly inside Blender via:

    blender --background <input.blend> --python tools/export_aqua_3d_glb.py -- --output <output.glb>
"""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
from pathlib import Path

DEFAULT_MAX_TEX_SIZE = 1024


def _in_blender() -> bool:
    try:
        import bpy  # noqa: F401
        return True
    except ImportError:
        return False


def _parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Export Aqua Blender 3D models to web-optimized .glb")
    parser.add_argument("--input", type=Path, help="Input .blend file path")
    parser.add_argument("--output", type=Path, help="Output .glb file path")
    parser.add_argument("--all", action="store_true", help="Export both mature.glb and q.glb")
    parser.add_argument(
        "--mature-blend",
        type=Path,
        default=Path(env_mature) if (env_mature := os.environ.get("AQUA_MATURE_BLEND")) else None,
        help="Input .blend for mature variant when using --all (or AQUA_MATURE_BLEND env)",
    )
    parser.add_argument(
        "--q-blend",
        type=Path,
        default=Path(env_q) if (env_q := os.environ.get("AQUA_Q_BLEND")) else None,
        help="Input .blend for Q variant when using --all (or AQUA_Q_BLEND env)",
    )
    parser.add_argument(
        "--out-dir",
        type=Path,
        default=Path("runtime/private-artifacts/oc-3d"),
        help="Output directory when using --all",
    )
    default_blender = os.environ.get("BLENDER_EXE") or shutil.which("blender")
    parser.add_argument(
        "--blender",
        type=Path,
        default=Path(default_blender) if default_blender else None,
        help="Path to blender executable (or BLENDER_EXE env / PATH lookup)",
    )
    parser.add_argument(
        "--max-tex-size",
        type=int,
        default=DEFAULT_MAX_TEX_SIZE,
        help="Maximum texture dimension in pixels (default: 1024)",
    )
    return parser.parse_args(argv)


def _run_blender_subprocess(blender_exe: Path, blend_path: Path, glb_path: Path, max_tex_size: int) -> None:
    if not blender_exe.is_file():
        raise FileNotFoundError(f"Blender executable not found: {blender_exe}")
    if not blend_path.is_file():
        raise FileNotFoundError(f"Blend file not found: {blend_path}")
    glb_path.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        str(blender_exe),
        "--background",
        str(blend_path.resolve()),
        "--python",
        str(Path(__file__).resolve()),
        "--",
        "--output",
        str(glb_path.resolve()),
        "--max-tex-size",
        str(max_tex_size),
    ]
    result = subprocess.run(cmd, check=False)
    if result.returncode != 0:
        raise RuntimeError(f"Blender export failed with exit code {result.returncode} for {blend_path}")


# ---------------------------------------------------------------------------
# Blender-side export implementation
# ---------------------------------------------------------------------------

def _downscale_oversized_images(max_size: int) -> None:
    import bpy

    for img in bpy.data.images:
        if img.source not in {"FILE", "GENERATED"} and img.packed_file is None:
            continue
        w, h = img.size[0], img.size[1]
        if w <= 0 or h <= 0:
            continue
        longest = max(w, h)
        if longest > max_size:
            scale = max_size / float(longest)
            new_w = max(1, int(round(w * scale)))
            new_h = max(1, int(round(h * scale)))
            img.scale(new_w, new_h)
            img.update()


def _prune_hidden_and_helpers() -> None:
    import bpy

    for obj in list(bpy.data.objects):
        if obj.type in {"CAMERA", "LIGHT"}:
            bpy.data.objects.remove(obj, do_unlink=True)
            continue
        if obj.type == "MESH" and obj.hide_render:
            bpy.data.objects.remove(obj, do_unlink=True)


def _fill_transparent_bake_pixels(image) -> None:
    """Dilate baked RGB into any unbaked alpha==0 gaps and fill remaining pixels with median RGB."""
    w, h = image.size[0], image.size[1]
    if w <= 0 or h <= 0:
        return
    try:
        import numpy as np

        arr = np.empty(w * h * 4, dtype=np.float32)
        image.pixels.foreach_get(arr)
        rgba = arr.reshape((h, w, 4))
        alpha = rgba[:, :, 3]
        valid = alpha > 0.05
        if not np.any(valid):
            return
        if not np.all(valid):
            rgb = rgba[:, :, :3].copy()
            median_rgb = np.median(rgb[valid], axis=0)
            filled = valid.copy()
            # 8 passes of 4-neighbor dilation cover any inter-triangle bake seams cleanly
            for _ in range(8):
                missing = ~filled
                if not np.any(missing):
                    break
                acc = np.zeros_like(rgb)
                cnt = np.zeros((h, w), dtype=np.float32)
                for dy, dx in ((-1, 0), (1, 0), (0, -1), (0, 1)):
                    shifted_v = np.roll(filled, shift=(dy, dx), axis=(0, 1))
                    shifted_c = np.roll(rgb, shift=(dy, dx), axis=(0, 1))
                    # Avoid wrap-around across borders
                    if dy == 1:
                        shifted_v[0, :] = False
                    elif dy == -1:
                        shifted_v[-1, :] = False
                    if dx == 1:
                        shifted_v[:, 0] = False
                    elif dx == -1:
                        shifted_v[:, -1] = False
                    acc[shifted_v] += shifted_c[shifted_v]
                    cnt[shifted_v] += 1.0
                grow = missing & (cnt > 0.0)
                if not np.any(grow):
                    break
                rgb[grow] = acc[grow] / cnt[grow, None]
                filled |= grow
            still_missing = ~filled
            if np.any(still_missing):
                rgb[still_missing] = median_rgb
            rgba[:, :, :3] = rgb
        rgba[:, :, 3] = 1.0
        image.pixels.foreach_set(rgba.ravel())
        image.update()
        return
    except ImportError:
        pass

    # Pure-Python fallback if numpy is absent
    pixels = list(image.pixels[:])
    samples = [
        (pixels[i], pixels[i + 1], pixels[i + 2])
        for i in range(0, len(pixels), 4)
        if pixels[i + 3] > 0.05
    ]
    if not samples:
        return
    rs = sorted(c[0] for c in samples)
    gs = sorted(c[1] for c in samples)
    bs = sorted(c[2] for c in samples)
    mid = len(samples) // 2
    med = (rs[mid], gs[mid], bs[mid])
    for i in range(0, len(pixels), 4):
        if pixels[i + 3] <= 0.05:
            pixels[i], pixels[i + 1], pixels[i + 2] = med
        pixels[i + 3] = 1.0
    image.pixels.foreach_set(pixels)
    image.update()


def _pack_image_as_jpeg(image, quality: int = 88) -> None:
    """Save an opaque Blender image as JPEG to a temp file and re-pack so glTF keeps image/jpeg."""
    import tempfile

    fd, tmp_name = tempfile.mkstemp(suffix=".jpg")
    os.close(fd)
    try:
        image.filepath_raw = tmp_name
        image.file_format = "JPEG"
        image.save()
        image.pack()
    finally:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass


def _apply_hsv_to_image(image, hue: float, sat: float, val: float, factor: float = 1.0):
    """Apply Blender Hue/Saturation/Value adjustment directly to an image copy."""
    import colorsys

    import bpy

    w, h = image.size[0], image.size[1]
    if w <= 0 or h <= 0:
        return image
    copy_img = bpy.data.images.new(
        name=f"{image.name}_hsv",
        width=w,
        height=h,
        alpha=False,
    )
    pixels = list(image.pixels[:])
    hue_shift = hue - 0.5
    out = [0.0] * len(pixels)
    for i in range(0, len(pixels), 4):
        r, g, b = pixels[i], pixels[i + 1], pixels[i + 2]
        hh, ss, vv = colorsys.rgb_to_hsv(max(0.0, r), max(0.0, g), max(0.0, b))
        nh = (hh + hue_shift) % 1.0
        ns = max(0.0, min(1.0, ss * sat))
        nv = max(0.0, vv * val)
        nr, ng, nb = colorsys.hsv_to_rgb(nh, ns, nv)
        out[i] = r * (1.0 - factor) + nr * factor
        out[i + 1] = g * (1.0 - factor) + ng * factor
        out[i + 2] = b * (1.0 - factor) + nb * factor
        out[i + 3] = 1.0
    copy_img.pixels.foreach_set(out)
    copy_img.update()
    _pack_image_as_jpeg(copy_img)
    return copy_img


def _find_output_node(node_tree):
    for node in node_tree.nodes:
        if node.type == "OUTPUT_MATERIAL" and node.is_active_output:
            return node
    for node in node_tree.nodes:
        if node.type == "OUTPUT_MATERIAL":
            return node
    return None


def _rebuild_as_principled(
    mat,
    *,
    base_color=(1.0, 1.0, 1.0, 1.0),
    image=None,
    vcol_layer: str | None = None,
    metallic: float = 0.0,
    roughness: float = 0.72,
    alpha: float = 1.0,
    use_image_alpha: bool = False,
    blend_method: str = "OPAQUE",
    emission_strength: float = 0.24,
) -> None:
    nt = mat.node_tree
    nt.nodes.clear()
    out = nt.nodes.new("ShaderNodeOutputMaterial")
    bsdf = nt.nodes.new("ShaderNodeBsdfPrincipled")
    bsdf.inputs["Metallic"].default_value = metallic
    bsdf.inputs["Roughness"].default_value = roughness
    bsdf.inputs["Alpha"].default_value = alpha
    if "Emission Strength" in bsdf.inputs:
        bsdf.inputs["Emission Strength"].default_value = emission_strength

    nt.links.new(bsdf.outputs["BSDF"], out.inputs["Surface"])

    if image is not None:
        tex = nt.nodes.new("ShaderNodeTexImage")
        tex.image = image
        nt.links.new(tex.outputs["Color"], bsdf.inputs["Base Color"])
        if "Emission Color" in bsdf.inputs and emission_strength > 0:
            nt.links.new(tex.outputs["Color"], bsdf.inputs["Emission Color"])
        if use_image_alpha:
            if blend_method == "CLIP":
                gt = nt.nodes.new("ShaderNodeMath")
                gt.operation = "GREATER_THAN"
                gt.inputs[1].default_value = 0.45
                nt.links.new(tex.outputs["Alpha"], gt.inputs[0])
                nt.links.new(gt.outputs["Value"], bsdf.inputs["Alpha"])
            else:
                nt.links.new(tex.outputs["Alpha"], bsdf.inputs["Alpha"])
    elif vcol_layer is not None:
        vc = nt.nodes.new("ShaderNodeVertexColor")
        vc.layer_name = vcol_layer
        nt.links.new(vc.outputs["Color"], bsdf.inputs["Base Color"])
        if "Emission Color" in bsdf.inputs and emission_strength > 0:
            nt.links.new(vc.outputs["Color"], bsdf.inputs["Emission Color"])
    else:
        bsdf.inputs["Base Color"].default_value = base_color
        if "Emission Color" in bsdf.inputs and emission_strength > 0:
            bsdf.inputs["Emission Color"].default_value = base_color

    if hasattr(mat, "blend_method"):
        mat.blend_method = blend_method
    if blend_method == "CLIP" and hasattr(mat, "alpha_threshold"):
        mat.alpha_threshold = 0.25 if alpha > 0.0 else 1.0
    if hasattr(mat, "use_backface_culling"):
        mat.use_backface_culling = False


def _ensure_uv_on_mesh(obj) -> None:
    import bpy

    if obj.type != "MESH" or not obj.data:
        return
    if len(obj.data.uv_layers) > 0:
        return
    bpy.ops.object.select_all(action="DESELECT")
    obj.select_set(True)
    bpy.context.view_layer.objects.active = obj
    obj.data.uv_layers.new(name="UVMap")
    bpy.ops.object.mode_set(mode="EDIT")
    bpy.ops.mesh.select_all(action="SELECT")
    bpy.ops.uv.smart_project(angle_limit=1.15192, island_margin=0.02)
    bpy.ops.object.mode_set(mode="OBJECT")


def _bake_procedural_material(mat, objects_using_mat: list, tex_size: int = 1024) -> None:
    """Bake complex procedural / multi-texture emission shader onto a clean 2D texture."""
    import bpy

    if not objects_using_mat:
        return

    # Ensure every mesh using this material has at least one UV map (smart-unwrapping UV-less meshes first).
    for obj in objects_using_mat:
        _ensure_uv_on_mesh(obj)

    # Create temporary joined copy without shape keys/modifiers so baking is clean and never mutates original shape keys.
    temp_objs = []
    for src in objects_using_mat:
        dup = src.copy()
        dup.data = src.data.copy()
        dup.modifiers.clear()
        if dup.data.shape_keys:
            dup.shape_key_clear()
        # Keep only the active UVMap name matching src's first UV layer (or active)
        while len(dup.data.uv_layers) > 1:
            # Keep the primary UV layer
            first_name = dup.data.uv_layers[0].name
            for uv in list(dup.data.uv_layers):
                if uv.name != first_name:
                    dup.data.uv_layers.remove(uv)
                    break
        bpy.context.scene.collection.objects.link(dup)
        temp_objs.append(dup)

    # Prepare material node tree: ensure Emission is directly wired to Output Material (bypass Light Path)
    nt = mat.node_tree
    out_node = _find_output_node(nt)
    emission_node = next((n for n in nt.nodes if n.type == "EMISSION"), None)
    if out_node and emission_node:
        for link in list(out_node.inputs["Surface"].links):
            nt.links.remove(link)
        nt.links.new(emission_node.outputs["Emission"], out_node.inputs["Surface"])

    # Create bake target image with alpha=True so unbaked regions start at alpha=0 (never black)
    safe_name = "".join(c if c.isalnum() or c in "_-" else "_" for c in mat.name)[:40]
    baked_img = bpy.data.images.new(name=f"baked_{safe_name}", width=tex_size, height=tex_size, alpha=True)
    bake_tex = nt.nodes.new("ShaderNodeTexImage")
    bake_tex.image = baked_img
    for n in nt.nodes:
        n.select = False
    bake_tex.select = True
    nt.nodes.active = bake_tex

    # Assign a dummy material to other slots on temp_objs so Cycles only bakes this material
    dummy_mat = bpy.data.materials.new(name="__bake_dummy__")
    dummy_mat.use_nodes = True
    for dup in temp_objs:
        mat_idx = None
        for idx, slot_mat in enumerate(dup.data.materials):
            if slot_mat == mat:
                mat_idx = idx
            else:
                dup.data.materials[idx] = dummy_mat
        if mat_idx is None:
            continue

    scene = bpy.context.scene
    prev_engine = scene.render.engine
    scene.render.engine = "CYCLES"
    scene.cycles.device = "CPU"
    scene.cycles.samples = 1
    scene.cycles.use_denoising = False
    if hasattr(scene.render.bake, "margin_type"):
        scene.render.bake.margin_type = "EXTEND"
    scene.render.bake.margin = 32

    bpy.ops.object.select_all(action="DESELECT")
    for dup in temp_objs:
        dup.select_set(True)
    bpy.context.view_layer.objects.active = temp_objs[0]
    if len(temp_objs) > 1:
        bpy.ops.object.join()
    bake_target = bpy.context.view_layer.objects.active

    bpy.ops.object.bake(type="EMIT", margin=32, use_clear=True)
    _fill_transparent_bake_pixels(baked_img)
    _pack_image_as_jpeg(baked_img)

    # Clean up temporary bake objects and dummy material
    bpy.data.objects.remove(bake_target, do_unlink=True)
    bpy.data.materials.remove(dummy_mat, do_unlink=True)
    scene.render.engine = prev_engine

    _rebuild_as_principled(
        mat,
        image=baked_img,
        roughness=0.80,
        emission_strength=0.25,
    )


def _collect_gn_removed_materials() -> set[str]:
    """Identify materials removed by Geometry Nodes modifiers on meshes (e.g., hidden original tail)."""
    import bpy

    removed: set[str] = set()
    depsgraph = bpy.context.evaluated_depsgraph_get()
    for obj in bpy.data.objects:
        if obj.type != "MESH" or not obj.data or obj.hide_render:
            continue
        has_gn = any(m.type == "NODES" and m.show_render for m in obj.modifiers)
        if not has_gn:
            continue
        orig_mats = {
            obj.material_slots[p.material_index].material.name
            for p in obj.data.polygons
            if p.material_index < len(obj.material_slots) and obj.material_slots[p.material_index].material
        }
        eval_obj = obj.evaluated_get(depsgraph)
        eval_mesh = eval_obj.to_mesh()
        try:
            eval_mats = {
                obj.material_slots[p.material_index].material.name
                for p in eval_mesh.polygons
                if p.material_index < len(obj.material_slots) and obj.material_slots[p.material_index].material
            }
        finally:
            eval_obj.to_mesh_clear()
        removed.update(orig_mats - eval_mats)
    return removed


def _apply_non_armature_modifiers() -> None:
    """Apply Geometry Nodes / cloth thickness modifiers on non-keyed meshes."""
    import bpy

    for obj in list(bpy.data.objects):
        if obj.type != "MESH" or not obj.data or obj.hide_render:
            continue
        if obj.data.shape_keys:
            continue
        non_armature = [m.name for m in obj.modifiers if m.type != "ARMATURE" and m.show_render]
        if not non_armature:
            continue
        bpy.ops.object.select_all(action="DESELECT")
        obj.select_set(True)
        bpy.context.view_layer.objects.active = obj
        for mod_name in non_armature:
            try:
                bpy.ops.object.modifier_apply(modifier=mod_name)
            except RuntimeError:
                pass


def _normalize_materials_for_gltf() -> None:
    import bpy

    gn_removed_mats = _collect_gn_removed_materials()

    # Map each material to the list of mesh objects referencing it
    mat_users: dict = {}
    for obj in bpy.data.objects:
        if obj.type != "MESH" or not obj.data:
            continue
        for slot in obj.material_slots:
            if slot.material:
                mat_users.setdefault(slot.material, []).append(obj)

    for mat, users in list(mat_users.items()):
        if not mat.use_nodes or not mat.node_tree:
            continue
        nt = mat.node_tree
        node_types = {n.type for n in nt.nodes}
        out_node = _find_output_node(nt)
        surface_link = (
            out_node.inputs["Surface"].links[0]
            if out_node and out_node.inputs["Surface"].is_linked
            else None
        )
        surface_is_transparent = bool(
            surface_link is not None and surface_link.from_node.type == "BSDF_TRANSPARENT"
        )

        # 1. Pure Transparent BSDF wired to output, GN-removed accessories, or VRM credit billboards -> invisible
        is_credit_banner = mat.name.startswith("VEE_Atlas") or (
            mat.name == "N00_000_Hair_00_HAIR_13"
            and any("_58" in getattr(n.image, "name", "") for n in nt.nodes if n.type == "TEX_IMAGE" and n.image)
        )
        if (
            surface_is_transparent
            or mat.name in gn_removed_mats
            or is_credit_banner
        ):
            if is_credit_banner:
                # Collapse credit billboard vertices into torso center so bounding box matches character ahoge
                for obj in users:
                    slot_indices = {i for i, s in enumerate(obj.material_slots) if s.material == mat}
                    vert_ids = {vi for p in obj.data.polygons if p.material_index in slot_indices for vi in p.vertices}
                    for vi in vert_ids:
                        obj.data.vertices[vi].co = (0.0, 0.0, 0.5)
                        if obj.data.shape_keys:
                            for kb in obj.data.shape_keys.key_blocks:
                                kb.data[vi].co = (0.0, 0.0, 0.5)
            _rebuild_as_principled(
                mat,
                base_color=(0.0, 0.0, 0.0, 0.0),
                alpha=0.0,
                blend_method="CLIP",
                emission_strength=0.0,
            )
            continue

        # 2. Pure Principled BSDF (e.g., Waist bow, Crown ribbons): tone down overly bright emission if needed
        if "BSDF_PRINCIPLED" in node_types and "MIX_SHADER" not in node_types and "EMISSION" not in node_types:
            bsdf = next(n for n in nt.nodes if n.type == "BSDF_PRINCIPLED")
            if bsdf.inputs["Base Color"].is_linked:
                # Vertex-color driven Principled materials must not carry white emissiveFactor
                if "Emission Strength" in bsdf.inputs:
                    bsdf.inputs["Emission Strength"].default_value = 0.0
            elif "Emission Strength" in bsdf.inputs and not bsdf.inputs["Emission Strength"].is_linked:
                if bsdf.inputs["Emission Strength"].default_value > 0.35:
                    bsdf.inputs["Emission Strength"].default_value = 0.22
            continue

        # 3. Legacy Mix with Factor == 1.0 and no texture (e.g., Mature organza skirt flounces)
        if "MIX_RGB" in node_types and "TEX_IMAGE" not in node_types and "ATTRIBUTE" not in node_types:
            mix_node = next(n for n in nt.nodes if n.type == "MIX_RGB")
            if not mix_node.inputs["Factor"].is_linked and mix_node.inputs["Factor"].default_value >= 0.999:
                c2 = tuple(mix_node.inputs["Color2"].default_value)
                _rebuild_as_principled(
                    mat,
                    base_color=c2,
                    roughness=0.58,
                    emission_strength=0.22,
                )
                continue

        # 4. Principled + Emission -> Mix Shader (Q skirt, petticoat, front bib, gold embroidery)
        if "BSDF_PRINCIPLED" in node_types and "EMISSION" in node_types and "MIX_SHADER" in node_types and "TEX_IMAGE" not in node_types:
            bsdf = next(n for n in nt.nodes if n.type == "BSDF_PRINCIPLED")
            vc = next((n for n in nt.nodes if n.type == "VERTEX_COLOR"), None)
            uses_vcol = bool(vc and bsdf.inputs["Base Color"].is_linked)
            base_val = tuple(bsdf.inputs["Base Color"].default_value)
            metallic = float(bsdf.inputs["Metallic"].default_value)
            roughness = float(bsdf.inputs["Roughness"].default_value)
            _rebuild_as_principled(
                mat,
                base_color=base_val,
                vcol_layer=(vc.layer_name or "") if uses_vcol else None,
                metallic=metallic,
                roughness=roughness,
                # glTF emissiveFactor is NOT multiplied by COLOR_0 vertex colors; keep 0.0 for vcol materials
                emission_strength=0.0 if uses_vcol else 0.24,
            )
            continue

        # 5. Simple Image -> Hue/Sat -> Emission (Mature hair)
        if "HUE_SAT" in node_types and "TEX_IMAGE" in node_types and "ATTRIBUTE" not in node_types and "MIX" not in node_types:
            tex = next(n for n in nt.nodes if n.type == "TEX_IMAGE")
            hsv = next(n for n in nt.nodes if n.type == "HUE_SAT")
            adj_img = _apply_hsv_to_image(
                tex.image,
                hsv.inputs["Hue"].default_value,
                hsv.inputs["Saturation"].default_value,
                hsv.inputs["Value"].default_value,
                hsv.inputs["Factor"].default_value,
            )
            _rebuild_as_principled(
                mat,
                image=adj_img,
                roughness=0.68,
                emission_strength=0.26,
            )
            continue

        # 6. Complex procedural / multi-UV / attribute-driven shaders -> bake EMIT to 2D texture
        procedural_markers = {
            "ATTRIBUTE",
            "NEW_GEOMETRY",
            "SEPXYZ",
            "MAP_RANGE",
            "SEPARATE_COLOR",
            "RGBTOBW",
            "MIX",
            "MIX_RGB",
        }
        if node_types & procedural_markers:
            # Whale tail meshes are smooth gradients -> 512px is crisp and compact; clothes/head -> 1024px
            is_tail = any("caudal" in u.name.lower() or "pelvis" in u.name.lower() for u in users)
            _bake_procedural_material(mat, users, tex_size=512 if is_tail else 1024)
            continue

        # 7. Standard anime Unlit/Emission + optional Transparent alpha cutout (Q skin/clothes/eyes, Mature skin/mouth/acc)
        if "EMISSION" in node_types:
            em = next(n for n in nt.nodes if n.type == "EMISSION")
            tex = next((n for n in nt.nodes if n.type == "TEX_IMAGE"), None)
            mix_shader = next((n for n in nt.nodes if n.type == "MIX_SHADER"), None)
            has_light_path = "LIGHT_PATH" in node_types
            # True alpha transparency exists when Mix Shader is NOT solely driven by Light Path
            uses_tex_alpha = False
            blend_mode = "OPAQUE"
            if mix_shader and not has_light_path and tex is not None:
                for link in nt.links:
                    if link.from_node == tex and link.from_socket.name == "Alpha":
                        uses_tex_alpha = True
                        # Use MASK (CLIP) for crisp depth-sorted eyes/iris/lashes/clothes; only BLEND for soft highlights
                        is_highlight = "eyehighlight" in mat.name.lower() or "eye_highlight" in mat.name.lower()
                        blend_mode = "BLEND" if is_highlight else "CLIP"
                        break

            base_col = tuple(em.inputs["Color"].default_value)
            _rebuild_as_principled(
                mat,
                base_color=base_col,
                image=tex.image if tex and tex.image else None,
                roughness=0.80,
                use_image_alpha=uses_tex_alpha,
                blend_method=blend_mode,
                emission_strength=0.26,
            )


def _strip_unused_color_attributes() -> None:
    """Remove vertex color layers from meshes whose normalized materials do not use Vertex Color."""
    import bpy

    for obj in bpy.data.objects:
        if obj.type != "MESH" or not obj.data or not obj.data.color_attributes:
            continue
        used_layers: set[str] = set()
        uses_any_active = False
        for slot in obj.material_slots:
            mat = slot.material
            if not mat or not mat.use_nodes or not mat.node_tree:
                continue
            for node in mat.node_tree.nodes:
                if node.type == "VERTEX_COLOR":
                    if node.layer_name:
                        used_layers.add(node.layer_name)
                    else:
                        uses_any_active = True

        if not used_layers and not uses_any_active:
            for attr in list(obj.data.color_attributes):
                obj.data.color_attributes.remove(attr)
        elif used_layers:
            for attr in list(obj.data.color_attributes):
                if attr.name not in used_layers:
                    obj.data.color_attributes.remove(attr)
            if obj.data.color_attributes:
                obj.data.color_attributes.active_color = obj.data.color_attributes[0]


def _export_inside_blender(output_glb: Path, max_tex_size: int) -> None:
    import bpy

    output_glb.parent.mkdir(parents=True, exist_ok=True)
    _prune_hidden_and_helpers()
    _downscale_oversized_images(max_tex_size)
    _normalize_materials_for_gltf()
    _apply_non_armature_modifiers()
    _strip_unused_color_attributes()

    bpy.ops.export_scene.gltf(
        filepath=str(output_glb.resolve()),
        export_format="GLB",
        export_image_format="AUTO",
        export_image_quality=88,
        export_texcoords=True,
        export_normals=True,
        export_materials="EXPORT",
        export_unused_images=False,
        export_unused_textures=False,
        export_vertex_color="ACTIVE",
        export_all_vertex_colors=False,
        export_cameras=False,
        export_lights=False,
        use_renderable=True,
        export_yup=True,
        export_animations=True,
        export_skins=True,
        export_morph=True,
        export_morph_normal=False,
        export_morph_tangent=False,
        export_try_sparse_sk=True,
        export_try_omit_sparse_sk=True,
        export_def_bones=False,
        export_optimize_animation_size=True,
    )


def main(argv: list[str] | None = None) -> int:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    if _in_blender():
        if "--" in raw_argv:
            raw_argv = raw_argv[raw_argv.index("--") + 1 :]
        args = _parse_args(raw_argv)
        if not args.output:
            raise SystemExit("--output is required when running inside Blender")
        _export_inside_blender(args.output, args.max_tex_size)
        return 0

    args = _parse_args(raw_argv)
    if args.blender is None:
        raise SystemExit("Specify --blender <path>, set BLENDER_EXE, or put blender on PATH")
    if args.all:
        if args.mature_blend is None or args.q_blend is None:
            raise SystemExit(
                "Specify --mature-blend and --q-blend (or set AQUA_MATURE_BLEND and AQUA_Q_BLEND) when using --all"
            )
        pairs = [
            (args.mature_blend, args.out_dir / "mature.glb"),
            (args.q_blend, args.out_dir / "q.glb"),
        ]
        for blend_path, glb_path in pairs:
            _run_blender_subprocess(args.blender, blend_path, glb_path, args.max_tex_size)
        return 0

    if not args.input or not args.output:
        raise SystemExit("Specify either --all or both --input and --output")
    _run_blender_subprocess(args.blender, args.input, args.output, args.max_tex_size)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
