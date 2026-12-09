"""Procedural 3D sample scene for Nova's Blender video path. Runs inside Blender:
blender -b --python agent/blender_scene.py
Renders SECONDS (env, default 5) of 720p24 PNG frames to /tmp/frames (OUT_DIR env).
Engine: ENGINE env = BLENDER_EEVEE_NEXT (needs GL, use xvfb-run) or CYCLES (pure CPU, default).
No external assets: everything is procedural, so nothing to licence."""
import bpy, math, os

SECONDS = int(os.environ.get("SECONDS", "5"))
FPS = 24
FRAMES = SECONDS * FPS
OUT = os.environ.get("OUT_DIR", "/tmp/frames")
ENGINE = os.environ.get("ENGINE", "CYCLES")

# wipe default scene
bpy.ops.wm.read_factory_settings(use_empty=True)
sc = bpy.context.scene
sc.render.engine = ENGINE
sc.render.resolution_x, sc.render.resolution_y = int(os.environ.get("RESX", "1280")), int(os.environ.get("RESY", "720"))
sc.render.fps = FPS
sc.frame_start, sc.frame_end = 1, FRAMES
sc.render.filepath = os.path.join(OUT, "f")
sc.render.image_settings.file_format = "PNG"
if ENGINE == "CYCLES":
    sc.cycles.samples = int(os.environ.get("SAMPLES", "16"))
    sc.cycles.use_denoising = True
    sc.cycles.device = "CPU"
os.makedirs(OUT, exist_ok=True)

# ground
bpy.ops.mesh.primitive_plane_add(size=30)
ground = bpy.context.object
gm = bpy.data.materials.new("ground"); gm.diffuse_color = (0.08, 0.09, 0.14, 1)
ground.data.materials.append(gm)

# hero cube
bpy.ops.mesh.primitive_cube_add(size=2, location=(0, 0, 1.2))
cube = bpy.context.object
bev = cube.modifiers.new("bev", "BEVEL"); bev.width = 0.15; bev.segments = 3
cm = bpy.data.materials.new("hero")
cm.diffuse_color = (0.2, 0.55, 1.0, 1)
cm.use_nodes = True
bsdf = cm.node_tree.nodes["Principled BSDF"]
bsdf.inputs["Base Color"].default_value = (0.2, 0.55, 1.0, 1)
bsdf.inputs["Metallic"].default_value = 0.6
bsdf.inputs["Roughness"].default_value = 0.25
cube.data.materials.append(cm)

# torus around it
bpy.ops.mesh.primitive_torus_add(major_radius=2.6, minor_radius=0.18, location=(0, 0, 1.2), rotation=(math.pi / 2, 0, 0))
tor = bpy.context.object
tm = bpy.data.materials.new("ring"); tm.diffuse_color = (1.0, 0.45, 0.1, 1)
tm.use_nodes = True
tb = tm.node_tree.nodes["Principled BSDF"]
tb.inputs["Base Color"].default_value = (1.0, 0.45, 0.1, 1)
tb.inputs["Metallic"].default_value = 0.9
tb.inputs["Roughness"].default_value = 0.2
tor.data.materials.append(tm)

# animation: cube spins, ring tilts, both deterministic functions of frame
cube.rotation_mode = "XYZ"
for f, ang in ((1, 0.0), (FRAMES, math.tau)):
    cube.rotation_euler = (ang * 0.5, ang * 0.25, ang)
    cube.keyframe_insert("rotation_euler", frame=f)
tor.rotation_mode = "XYZ"
for f, ang in ((1, math.pi / 2), (FRAMES, math.pi / 2 + math.tau)):
    tor.rotation_euler = (ang, 0, ang * 0.5)
    tor.keyframe_insert("rotation_euler", frame=f)
for ob in (cube, tor):
    for fc in ob.animation_data.action.fcurves:
        for kp in fc.keyframe_points:
            kp.interpolation = "LINEAR"

# light + world
bpy.ops.object.light_add(type="AREA", location=(4, -4, 6))
key = bpy.context.object
key.data.energy = 1200
key.data.shape = "DISK"; key.data.size = 5
bpy.ops.object.light_add(type="POINT", location=(-4, 3, 2.5))
fill = bpy.context.object
fill.data.energy = 300
fill.data.color = (1.0, 0.5, 0.2)
w = bpy.data.worlds.new("w"); sc.world = w
w.use_nodes = True
w.node_tree.nodes["Background"].inputs[0].default_value = (0.015, 0.02, 0.05, 1)
w.node_tree.nodes["Background"].inputs[1].default_value = 1.0

# camera with a slow push-in, always aimed at the cube
bpy.ops.object.camera_add(location=(0, -9, 3.2))
cam = bpy.context.object
sc.camera = cam
bpy.ops.object.empty_add(location=(0, 0, 1.2))
target = bpy.context.object
con = cam.constraints.new("TRACK_TO")
con.target = target
con.track_axis = "TRACK_NEGATIVE_Z"
con.up_axis = "UP_Y"
for f, dist in ((1, 9.0), (FRAMES, 6.5)):
    cam.location = (0, -dist, 3.2)
    cam.keyframe_insert("location", frame=f)
for fc in cam.animation_data.action.fcurves:
    for kp in fc.keyframe_points:
        kp.interpolation = "LINEAR"

bpy.ops.render.render(animation=True)
print("BLENDER_SAMPLE_DONE frames=%d engine=%s" % (FRAMES, ENGINE))
