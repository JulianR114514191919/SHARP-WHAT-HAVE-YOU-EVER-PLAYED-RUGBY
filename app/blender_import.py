import json
import math
import sys
import time
from pathlib import Path

import bpy
import numpy as np

argv = sys.argv[sys.argv.index("--") + 1 :]
job = Path(argv[0]).resolve()
long_side = int(argv[1]) if len(argv) > 1 else 1280
samples = int(argv[2]) if len(argv) > 2 else 16
t0 = time.time()

meta = json.loads((job / "job.json").read_text(encoding="utf-8"))
m = meta["media"]
d = np.load(job / "pts.npz")
keep = d["opa"] > 0.05
P, lin, smid = d["P"][keep], d["lin"][keep], d["smid"][keep]
w, h = m["photo_px"]
f_px = meta["sharp"]["f_px"]
foot = np.maximum(P[:, 2], 1e-3) * max(w, h) / (768.0 * f_px)
rad = np.clip(1.5 * smid, 0.6 * foot, 3.0 * foot).astype(np.float32)
pos = np.stack([P[:, 0], P[:, 2], -P[:, 1]], 1).astype(np.float32)
col = np.c_[lin, np.ones(len(lin), np.float32)].astype(np.float32)
print(f"P read {len(pos)}", flush=True)

bpy.ops.wm.read_factory_settings(use_empty=True)
scene = bpy.context.scene
scene.name = "SHARP"

me = bpy.data.meshes.new("SHARP_點")
me.vertices.add(len(pos))
me.vertices.foreach_set("co", pos.ravel())
ca = me.color_attributes.new(name="Col", type="FLOAT_COLOR", domain="POINT")
ca.data.foreach_set("color", col.ravel())
me.color_attributes.active_color = ca
me.attributes.new(name="radius", type="FLOAT", domain="POINT").data.foreach_set("value", rad)
me.update()
obj = bpy.data.objects.new("SHARP_3D", me)
scene.collection.objects.link(obj)

mat = bpy.data.materials.new("SHARP_照片顏色")
if bpy.app.version < (5, 0, 0):
    mat.use_nodes = True
nt = mat.node_tree
nt.nodes.clear()
attr = nt.nodes.new("ShaderNodeAttribute")
attr.attribute_type = "GEOMETRY"
attr.attribute_name = "Col"
attr.location = (-400, 0)
emi = nt.nodes.new("ShaderNodeEmission")
emi.inputs["Strength"].default_value = 1.0
outn = nt.nodes.new("ShaderNodeOutputMaterial")
outn.location = (250, 0)
nt.links.new(attr.outputs["Color"], emi.inputs["Color"])
nt.links.new(emi.outputs["Emission"], outn.inputs["Surface"])

ng = bpy.data.node_groups.new("SHARP 點變小球", "GeometryNodeTree")
ng.interface.new_socket(name="Geometry", in_out="INPUT", socket_type="NodeSocketGeometry")
ratio = ng.interface.new_socket(name="視窗顯示比例", in_out="INPUT", socket_type="NodeSocketFloat")
ratio.default_value, ratio.min_value, ratio.max_value = 0.3, 0.01, 1.0
ratio.description = "3D 視窗裡顯示幾成的點（算圖時一律全部都在）"
ng.interface.new_socket(name="Geometry", in_out="OUTPUT", socket_type="NodeSocketGeometry")
N = ng.nodes
gi, go = N.new("NodeGroupInput"), N.new("NodeGroupOutput")
isv = N.new("GeometryNodeIsViewport")
one_minus = N.new("ShaderNodeMath")
one_minus.operation = "SUBTRACT"
one_minus.inputs[0].default_value = 1.0
rnd = N.new("FunctionNodeRandomValue")
rnd.data_type = "BOOLEAN"
both = N.new("FunctionNodeBooleanMath")
both.operation = "AND"
dele = N.new("GeometryNodeDeleteGeometry")
dele.domain = "POINT"
m2p = N.new("GeometryNodeMeshToPoints")
na = N.new("GeometryNodeInputNamedAttribute")
na.data_type = "FLOAT"
na.inputs["Name"].default_value = "radius"
sm = N.new("GeometryNodeSetMaterial")
sm.inputs["Material"].default_value = mat
L = ng.links
L.new(gi.outputs["視窗顯示比例"], one_minus.inputs[1])
L.new(one_minus.outputs[0], rnd.inputs["Probability"])
L.new(isv.outputs[0], both.inputs[0])
L.new(gi.outputs["Geometry"], dele.inputs["Geometry"])
L.new(both.outputs[0], dele.inputs["Selection"])
L.new(dele.outputs["Geometry"], m2p.inputs["Mesh"])
L.new(na.outputs["Attribute"], m2p.inputs["Radius"])
L.new(m2p.outputs["Points"], sm.inputs["Geometry"])
L.new(sm.outputs["Geometry"], go.inputs["Geometry"])
for i, n in enumerate((gi, isv, one_minus, rnd, both, dele, na, m2p, sm, go)):
    n.location = (i * 190 - 900, 0)
mod = obj.modifiers.new("SHARP 點變小球", "NODES")
mod.node_group = ng

bool_out = next(s for s in rnd.outputs if s.type == "BOOLEAN")
L.new(bool_out, both.inputs[1])

cd = bpy.data.cameras.new("相機_原照片")
cd.sensor_fit = "HORIZONTAL"
cd.angle_x = 2 * math.atan(w / 2 / f_px)
cd.clip_start, cd.clip_end = 0.02, 1000.0
cam = bpy.data.objects.new("相機_原照片", cd)
cam.rotation_euler = (math.pi / 2, 0.0, 0.0)
scene.collection.objects.link(cam)
scene.camera = cam
focus = bpy.data.objects.new("主體位置", None)
focus.empty_display_type = "SPHERE"
focus.empty_display_size = 0.05 * m["zc"]
focus.location = (0.0, m["zc"], 0.0)
scene.collection.objects.link(focus)
cd.dof.focus_object = focus
cd.dof.use_dof = False

world = bpy.data.worlds.new("World")
if bpy.app.version < (5, 0, 0):
    world.use_nodes = True
bg = world.node_tree.nodes.get("Background")
bg.inputs["Color"].default_value = (0, 0, 0, 1)
scene.world = world

scene.render.engine = "CYCLES"
prefs = bpy.context.preferences.addons["cycles"].preferences
device = "CPU"
for dev_type in ("OPTIX", "CUDA"):
    try:
        prefs.compute_device_type = dev_type
        prefs.get_devices()
        gpus = [dv for dv in prefs.devices if dv.type == dev_type]
        if gpus:
            for dv in prefs.devices:
                dv.use = dv.type == dev_type
            device = dev_type
            break
    except Exception:
        continue
scene.cycles.device = "GPU" if device != "CPU" else "CPU"
scene.cycles.samples = 64
scene.cycles.use_denoising = True
scene.view_settings.view_transform = "Standard"
scene.view_settings.look = "None"
scale = 1536 / max(w, h)
scene.render.resolution_x = max(2, round(w * scale))
scene.render.resolution_y = max(2, round(h * scale))
scene.render.resolution_percentage = 100

for scr in bpy.data.screens:
    for area in scr.areas:
        if area.type != "VIEW_3D":
            continue
        for sp in area.spaces:
            if sp.type == "VIEW_3D":
                sp.shading.type = "MATERIAL"
                sp.clip_start, sp.clip_end = 0.02, 1000.0
                if sp.region_3d is not None:
                    sp.region_3d.view_perspective = "CAMERA"

blend = job / "scene.blend"
bpy.ops.wm.save_as_mainfile(filepath=str(blend), compress=True)
print(f"P saved {blend.stat().st_size}", flush=True)

s2 = long_side / max(w, h)
scene.render.resolution_x = max(2, round(w * s2))
scene.render.resolution_y = max(2, round(h * s2))
scene.cycles.samples = samples
scene.render.image_settings.file_format = "JPEG"
scene.render.image_settings.quality = 90
scene.render.filepath = str(job / "blender_preview.jpg")
t = time.time()
bpy.ops.render.render(write_still=True)
print(f"P rendered {time.time() - t:.1f}", flush=True)
print("RESULT " + json.dumps({"points": int(len(pos)), "device": device, "seconds": round(time.time() - t0, 1)}), flush=True)
