#!/usr/bin/env python3
"""Export one Unity scene bundle as a Blender-readable OBJ scene.

This is intentionally a small, dependency-free scene exporter on top of
UnityPy.  It keeps GameObject transforms and writes the visible MeshFilter /
MeshRenderer instances as one OBJ file.
"""

from __future__ import annotations

import argparse
import math
import re
import struct
from pathlib import Path

import UnityPy


IDENTITY = (
    (1.0, 0.0, 0.0, 0.0),
    (0.0, 1.0, 0.0, 0.0),
    (0.0, 0.0, 1.0, 0.0),
    (0.0, 0.0, 0.0, 1.0),
)


def pptr_obj(ptr):
    try:
        return ptr.deref()
    except Exception:
        return None


def mat_mul(a, b):
    return tuple(
        tuple(sum(a[i][k] * b[k][j] for k in range(4)) for j in range(4))
        for i in range(4)
    )


def transform_matrix(t):
    p = t.m_LocalPosition
    q = t.m_LocalRotation
    s = t.m_LocalScale
    x, y, z, w = float(q.x), float(q.y), float(q.z), float(q.w)
    xx, yy, zz = x * x, y * y, z * z
    xy, xz, yz = x * y, x * z, y * z
    wx, wy, wz = w * x, w * y, w * z
    r = (
        (1 - 2 * (yy + zz), 2 * (xy - wz), 2 * (xz + wy), float(p.x)),
        (2 * (xy + wz), 1 - 2 * (xx + zz), 2 * (yz - wx), float(p.y)),
        (2 * (xz - wy), 2 * (yz + wx), 1 - 2 * (xx + yy), float(p.z)),
        (0.0, 0.0, 0.0, 1.0),
    )
    return (
        (r[0][0] * float(s.x), r[0][1] * float(s.y), r[0][2] * float(s.z), r[0][3]),
        (r[1][0] * float(s.x), r[1][1] * float(s.y), r[1][2] * float(s.z), r[1][3]),
        (r[2][0] * float(s.x), r[2][1] * float(s.y), r[2][2] * float(s.z), r[2][3]),
        (0.0, 0.0, 0.0, 1.0),
    )


def apply_matrix(m, v):
    x, y, z = v
    return (
        m[0][0] * x + m[0][1] * y + m[0][2] * z + m[0][3],
        m[1][0] * x + m[1][1] * y + m[1][2] * z + m[1][3],
        m[2][0] * x + m[2][1] * y + m[2][2] * z + m[2][3],
    )


def safe_name(value, fallback):
    value = str(value or fallback)
    value = re.sub(r"[^A-Za-z0-9_.()\-]+", "_", value).strip("_")
    return value[:180] or fallback


def material_color(material):
    try:
        colors = material.m_SavedProperties.m_Colors
        for key in ("_BaseColor", "_Color", "_TintColor"):
            for k, value in colors.items():
                if k == key or key in k:
                    return tuple(max(0.0, min(1.0, float(getattr(value, c)))) for c in "rgba")
    except Exception:
        pass
    return (0.55, 0.55, 0.55, 1.0)


def decode_mesh(mesh_reader):
    data = mesh_reader.read()
    vd = data.m_VertexData
    count = int(vd.m_VertexCount)
    raw = bytes(vd.m_DataSize)
    if count <= 0 or not raw:
        return None
    stride = len(raw) // count
    channels = vd.m_Channels
    if not channels or channels[0].dimension < 3 or channels[0].format != 0:
        return None
    pos_offset = int(channels[0].offset)
    vertices = [
        struct.unpack_from("<3f", raw, i * stride + pos_offset)
        for i in range(count)
    ]

    index_bytes = bytes(data.m_IndexBuffer)
    index_size = 2 if int(data.m_IndexFormat) == 0 else 4
    index_fmt = "<H" if index_size == 2 else "<I"
    faces = []
    for submesh in data.m_SubMeshes:
        if int(getattr(submesh, "topology", 0) or 0) != 0:
            continue
        first = int(submesh.firstByte)
        total = int(submesh.indexCount)
        if first < 0 or first + total * index_size > len(index_bytes):
            continue
        indices = [
            struct.unpack_from(index_fmt, index_bytes, first + i * index_size)[0]
            + int(getattr(submesh, "baseVertex", 0) or 0)
            for i in range(total)
        ]
        for i in range(0, len(indices) - 2, 3):
            a, b, c = indices[i : i + 3]
            if max(a, b, c) < count:
                faces.append((a, b, c))
    return vertices, faces


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("bundle", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)

    env = UnityPy.Environment()
    env.load_file(str(args.bundle))
    # Level scenes reference shared meshes from this sibling bundle.  Loading
    # it here makes props and character meshes available to the OBJ export.
    shared_models = args.bundle.parent / "assets_assets_assets" / "models.bundle"
    if shared_models.is_file():
        print(f"loading shared models: {shared_models}")
        env.load_file(str(shared_models))
    transforms = {}
    gameobjects = {}
    components = {}
    meshfilters = []
    renderers = {}
    materials = {"mat_default": (0.55, 0.55, 0.55, 1.0)}

    for obj in env.objects:
        if obj.type.name == "GameObject":
            try:
                go = obj.read()
                gameobjects[obj.path_id] = go
                comps = []
                for pair in go.m_Component:
                    component = pptr_obj(pair.component)
                    if component:
                        comps.append(component)
                components[obj.path_id] = comps
            except Exception:
                continue
        elif obj.type.name == "Transform":
            try:
                data = obj.read()
                go = pptr_obj(data.m_GameObject)
                if go:
                    transforms[go.path_id] = (obj, data)
            except Exception:
                continue
        elif obj.type.name == "Material":
            try:
                data = obj.read()
                materials[safe_name(data.m_Name, f"mat_{obj.path_id}")] = material_color(data)
            except Exception:
                continue

    for go_id, comps in components.items():
        for component in comps:
            try:
                data = component.read()
            except Exception:
                continue
            if component.type.name == "MeshFilter":
                meshfilters.append((go_id, component, data))
            elif component.type.name == "MeshRenderer":
                renderers[go_id] = (component, data)

    parent_by_go = {}
    for go_id, (_, t) in transforms.items():
        father = pptr_obj(t.m_Father)
        if father:
            try:
                parent_go = pptr_obj(father.read().m_GameObject)
                if parent_go:
                    parent_by_go[go_id] = parent_go.path_id
            except Exception:
                pass

    world_cache = {}
    active_cache = {}

    def is_active(go_id, visiting=None):
        if go_id in active_cache:
            return active_cache[go_id]
        visiting = visiting or set()
        if go_id in visiting:
            return True
        visiting.add(go_id)
        result = bool(gameobjects.get(go_id) and gameobjects[go_id].m_IsActive)
        if result and go_id in parent_by_go:
            result = is_active(parent_by_go[go_id], visiting)
        active_cache[go_id] = result
        return result

    def world_matrix(go_id, visiting=None):
        if go_id in world_cache:
            return world_cache[go_id]
        visiting = visiting or set()
        if go_id in visiting or go_id not in transforms:
            return IDENTITY
        visiting.add(go_id)
        local = transform_matrix(transforms[go_id][1])
        parent = world_matrix(parent_by_go[go_id], visiting) if go_id in parent_by_go else IDENTITY
        world_cache[go_id] = mat_mul(parent, local)
        return world_cache[go_id]

    mesh_cache = {}
    combined_exported = set()
    out_obj = args.output / "level2-2.obj"
    out_mtl = args.output / "level2-2.mtl"
    vertex_count = face_count = object_count = skipped = 0
    material_names = set(materials)

    with out_obj.open("w", encoding="utf-8") as obj:
        obj.write("# ULTRAKILL Level 2-2 exported from Unity bundle\n")
        obj.write("# Import this file in Blender with File > Import > Wavefront (.obj)\n")
        obj.write("mtllib level2-2.mtl\n\n")
        for go_id, _, filter_data in meshfilters:
            if not is_active(go_id) or go_id not in renderers:
                skipped += 1
                continue
            renderer = renderers[go_id][1]
            if not bool(getattr(renderer, "m_Enabled", True)):
                skipped += 1
                continue
            mesh_reader = pptr_obj(filter_data.m_Mesh)
            if not mesh_reader:
                skipped += 1
                continue
            try:
                mesh_name = str(mesh_reader.read().m_Name or "")
            except Exception:
                mesh_name = ""
            is_combined = mesh_name.startswith("Combined Mesh")
            # Unity's static-batching meshes already contain world-space
            # vertices.  They must be exported once at identity, otherwise
            # the scene transform is applied a second time.
            if is_combined and mesh_reader.path_id in combined_exported:
                skipped += 1
                continue
            if mesh_reader.path_id not in mesh_cache:
                try:
                    mesh_cache[mesh_reader.path_id] = decode_mesh(mesh_reader)
                except Exception:
                    mesh_cache[mesh_reader.path_id] = None
            decoded = mesh_cache[mesh_reader.path_id]
            if not decoded:
                skipped += 1
                continue
            vertices, faces = decoded
            if not faces:
                skipped += 1
                continue
            go = gameobjects.get(go_id)
            name_source = mesh_name if is_combined else getattr(go, "m_Name", "object")
            name = safe_name(name_source, f"object_{go_id}")
            obj.write(f"g {name}_{go_id}\n")
            material_name = "mat_default"
            try:
                if renderer.m_Materials:
                    mat_reader = pptr_obj(renderer.m_Materials[0])
                    if mat_reader:
                        mat_data = mat_reader.read()
                        material_name = safe_name(mat_data.m_Name, f"mat_{mat_reader.path_id}")
                        material_names.add(material_name)
            except Exception:
                pass
            obj.write(f"usemtl {material_name}\n")
            matrix = IDENTITY if is_combined else world_matrix(go_id)
            base = vertex_count + 1
            for vertex in vertices:
                x, y, z = apply_matrix(matrix, vertex)
                obj.write(f"v {x:.7g} {y:.7g} {z:.7g}\n")
            for a, b, c in faces:
                obj.write(f"f {base + a} {base + b} {base + c}\n")
            obj.write("\n")
            vertex_count += len(vertices)
            face_count += len(faces)
            object_count += 1
            if is_combined:
                combined_exported.add(mesh_reader.path_id)
            if object_count % 250 == 0:
                print(f"exported {object_count} objects, {vertex_count} vertices")

    with out_mtl.open("w", encoding="utf-8") as mtl:
        mtl.write("# Simple Blender-compatible materials; Unity shader effects are not represented.\n")
        for name in sorted(material_names):
            color = materials.get(name, materials["mat_default"])
            r, g, b, a = color
            mtl.write(f"newmtl {name}\nKd {r:.6g} {g:.6g} {b:.6g}\nd {a:.6g}\nillum 2\n\n")

    readme = args.output / "README.txt"
    readme.write_text(
        "ULTRAKILL Level 2-2 Blender export\n\n"
        "Open level2-2.obj in Blender (File > Import > Wavefront OBJ).\n"
        "Object transforms and visible MeshFilter geometry are included.\n"
        "Unity-only lighting, scripts, particles, portals and shader effects are not included.\n\n"
        f"Objects: {object_count}\nVertices: {vertex_count}\nFaces: {face_count}\nSkipped: {skipped}\n",
        encoding="utf-8",
    )
    print(f"done: {out_obj}")
    print(f"objects={object_count} vertices={vertex_count} faces={face_count} skipped={skipped}")


if __name__ == "__main__":
    main()
