# SPDX-License-Identifier: MIT
"""Standalone Blender entry point for a validated geometry description.

This file runs in a clean Blender process. No Teamwork imports, model text,
network requests, external assets, or user scripts are needed.
"""

import json
import math
from pathlib import Path


def linear(channel):
    value = int(channel, 16) / 255
    return value / 12.92 if value <= 0.04045 else ((value + 0.055) / 1.055) ** 2.4


def finish(bpy, part, materials):
    color = part["color"].upper()
    metallic = part.get("metallic", 0)
    roughness = part.get("roughness", 0.48)
    key = color, metallic, roughness
    if key not in materials:
        rgba = tuple(linear(color[k:k+2]) for k in (1, 3, 5)) + (1.0,)
        material = bpy.data.materials.new(name=f"Surface {len(materials)+1:02d}")
        material.diffuse_color, material.metallic, material.roughness = rgba, metallic, roughness
        material.use_nodes = True
        shader = next(n for n in material.node_tree.nodes if n.type == "BSDF_PRINCIPLED")
        for field, value in (("Base Color", rgba), ("Roughness", roughness), ("Metallic", metallic)):
            shader.inputs[field].default_value = value
        materials[key] = material
    return materials[key]


def build(bpy, part, number, materials):
    shape = part["shape"]
    sides = part.get("sides", 16)
    ops = bpy.ops.mesh
    if shape == "mesh":
        geometry = bpy.data.meshes.new("Mesh")
        geometry.from_pydata(part["vertices"], [], part["faces"])
        if geometry.validate():
            raise ValueError("Invalid mesh")
        geometry.update()
        obj = bpy.data.objects.new("Mesh", geometry)
        bpy.context.scene.collection.objects.link(obj)
    else:
        if shape == "box":
            ops.primitive_cube_add(size=1)
        elif shape == "cylinder":
            ops.primitive_cylinder_add(vertices=sides)
        elif shape == "cone":
            ops.primitive_cone_add(vertices=sides)
        elif shape == "sphere":
            ops.primitive_uv_sphere_add(segments=sides, ring_count=max(3, sides // 2))
        elif shape == "torus":
            ops.primitive_torus_add(major_segments=sides, minor_segments=12,
                                    major_radius=0.78, minor_radius=0.22)
        else:
            raise ValueError("Unsupported shape")
        obj = bpy.context.active_object
        obj.dimensions = part["size"]
        # Apply the dimensions directly to this mesh, preserving editable local transforms.
        scale = tuple(obj.scale)
        for vertex in obj.data.vertices:
            vertex.co = tuple(a * b for a, b in zip(vertex.co, scale))
        obj.scale = (1, 1, 1)
        obj.data.update()
        if part.get("bevel"):
            edge = obj.modifiers.new("Edge", "BEVEL")
            edge.width, edge.segments = part["bevel"], 2
        if shape in ("sphere", "torus"):
            for face in obj.data.polygons:
                face.use_smooth = True
    obj.name = obj.data.name = f"{number:03d} {shape.title()}"
    obj.location = part["at"]
    obj.rotation_euler = tuple(map(math.radians, part.get("rotate", (0, 0, 0))))
    obj.data.materials.append(finish(bpy, part, materials))


def main():
    import bpy
    from mathutils import Vector

    if bpy.app.online_access or bpy.context.preferences.filepaths.use_scripts_auto_execute:
        raise RuntimeError("Blender must be offline with script execution disabled")
    parts = json.loads(Path("geometry.json").read_bytes())["parts"]
    bpy.ops.wm.read_factory_settings(use_empty=True)
    materials = {}
    for number, part in enumerate(parts, 1):
        build(bpy, part, number, materials)
    bpy.context.view_layer.update()
    scene = bpy.context.scene
    bpy.ops.object.select_all(action="DESELECT")
    if len(scene.objects) != len(parts) or any(o.type != "MESH" or not o.data.polygons for o in scene.objects):
        raise ValueError("Missing geometry")
    corners = [o.matrix_world @ Vector(corner) for o in scene.objects for corner in o.bound_box]
    low, high = (Vector([op(column) for column in zip(*corners)]) for op in (min, max))
    for screen in bpy.data.screens:
        for area in screen.areas:
            for space in area.spaces:
                if space.type == "FILE_BROWSER" and space.params:
                    # Blender's default browser can remember the temporary home directory.
                    space.params.directory = b"//"
                if space.type == "VIEW_3D":
                    space.shading.color_type = "MATERIAL"
                    space.region_3d.view_location = (low + high) / 2
                    space.region_3d.view_distance = max(0.01, (high - low).length * 1.25)
    if bpy.ops.wm.save_as_mainfile(filepath="model.blend", compress=False, copy=True,
                                    relative_remap=False) != {"FINISHED"}:
        raise RuntimeError("Blender save failed")
    if bpy.ops.export_scene.gltf(filepath="model.glb", export_format="GLB",
                                  export_apply=True, export_animations=False) != {"FINISHED"}:
        raise RuntimeError("GLB export failed")


if __name__ == "__main__":
    main()
