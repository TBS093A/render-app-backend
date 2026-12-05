"""Runs inside Blender (never imported by the backend): synthetic training images of a scene.

The backend passes it to ``blender --python-expr`` after a line ``ARGS = {...}`` (see
``xgpu.workloads.blender_synthetic``). For every image index of the chunk it places a camera on a
sphere around the labelled objects and a sun, both drawn from ``random.Random(seed, index)`` -
so an image can be re-rendered elsewhere identically (result verification) - renders it and
labels it:

    <out>/images/img_<index>.png
    <out>/labels/coco_<start>_<end>.json    COCO: images, annotations (bbox), categories

Boxes come from the object's evaluated mesh vertices projected into the image (occlusion is not
taken into account). Each image also carries ``xgpu``: camera pose (camera-to-world, Blender
convention: -Z forward), pinhole intrinsics and the sun.
"""

import json
import math
import os
import random

import bpy
from bpy_extras.object_utils import world_to_camera_view
from mathutils import Vector

args = ARGS  # noqa: F821 - defined by the backend in front of this script
scene = bpy.context.scene
OUT = args["out"]


def labelled_objects():
    name = args.get("collection")
    if name and name not in bpy.data.collections:
        raise SystemExit(f"collection {name!r} not found in the scene")
    pool = bpy.data.collections[name].all_objects if name else scene.objects
    return sorted((o for o in pool if o.type == "MESH" and not o.hide_render), key=lambda o: o.name)


def category(obj):
    """The object's custom property ``category``, else its name without Blender's .001 suffix."""
    return str(obj.get("category") or obj.name.split(".")[0])


objects = labelled_objects()
if not objects:
    raise SystemExit("no mesh objects to label")
categories = sorted({category(o) for o in objects})
category_ids = {name: number for number, name in enumerate(categories, start=1)}

corners = [o.matrix_world @ Vector(corner) for o in objects for corner in o.bound_box]
center = sum(corners, Vector()) / len(corners)
radius = max((corner - center).length for corner in corners) or 1.0

target = bpy.data.objects.new("xgpu_target", None)
target.location = center
camera = bpy.data.objects.new("xgpu_camera", bpy.data.cameras.new("xgpu_camera"))
sun = bpy.data.objects.new("xgpu_sun", bpy.data.lights.new("xgpu_sun", "SUN"))
for obj in (target, camera, sun):
    scene.collection.objects.link(obj)
aim = camera.constraints.new("TRACK_TO")
aim.target, aim.track_axis, aim.up_axis = target, "TRACK_NEGATIVE_Z", "UP_Y"
scene.camera = camera

scene.render.image_settings.file_format = "PNG"
width = round(scene.render.resolution_x * scene.render.resolution_percentage / 100)
height = round(scene.render.resolution_y * scene.render.resolution_percentage / 100)


def filling_distance(lens):
    """Camera distance at which the labelled objects' bounding sphere just fills the frame
    (its narrower side; the sensor width spans the wider side - sensor fit AUTO)."""
    narrow = camera.data.sensor_width / 2 * min(width, height) / max(width, height)
    return radius / math.sin(math.atan(narrow / lens))


def place(rng):
    """Camera and sun for one image; returns what the label records about them."""
    camera.data.lens = rng.uniform(*args["focal_length"])
    distance = filling_distance(camera.data.lens) * rng.uniform(*args["camera_distance"])
    azimuth = rng.uniform(0.0, 2 * math.pi)
    elevation = math.radians(rng.uniform(*args["camera_elevation"]))
    camera.location = center + distance * Vector(
        (math.cos(elevation) * math.cos(azimuth), math.cos(elevation) * math.sin(azimuth), math.sin(elevation))
    )
    sun.rotation_euler = (math.radians(rng.uniform(0.0, 60.0)), 0.0, rng.uniform(0.0, 2 * math.pi))
    sun.data.energy = rng.uniform(*args["sun_strength"])
    bpy.context.view_layer.update()
    focal_px = camera.data.lens * max(width, height) / camera.data.sensor_width  # sensor fit AUTO
    return {
        "camera_to_world": [list(row) for row in camera.matrix_world],
        "intrinsics": [[focal_px, 0.0, width / 2], [0.0, focal_px, height / 2], [0.0, 0.0, 1.0]],
        "lens_mm": camera.data.lens,
        "sun": {"rotation_euler": list(sun.rotation_euler), "strength": sun.data.energy},
    }


def bbox(obj, depsgraph):
    """[x, y, w, h] in pixels (top-left origin) of the visible part of ``obj``, or None."""
    evaluated = obj.evaluated_get(depsgraph)
    mesh = evaluated.to_mesh()
    try:
        points = [world_to_camera_view(scene, camera, evaluated.matrix_world @ v.co) for v in mesh.vertices]
    finally:
        evaluated.to_mesh_clear()
    points = [p for p in points if p.z > 0]  # in front of the camera
    if not points:
        return None
    xs = [min(max(p.x, 0.0), 1.0) for p in points]
    ys = [min(max(p.y, 0.0), 1.0) for p in points]
    x0, x1 = min(xs) * width, max(xs) * width
    y0, y1 = (1.0 - max(ys)) * height, (1.0 - min(ys)) * height
    if x1 - x0 < 1 or y1 - y0 < 1:
        return None
    return [round(x0, 2), round(y0, 2), round(x1 - x0, 2), round(y1 - y0, 2)]


os.makedirs(f"{OUT}/images", exist_ok=True)
os.makedirs(f"{OUT}/labels", exist_ok=True)
images, annotations = [], []
start, end = args["start"], args["end"]
for index in range(start, end + 1):
    pose = place(random.Random(args["seed"] * 1_000_003 + index))
    name = f"img_{index:06d}.png"
    scene.render.filepath = f"{OUT}/images/{name}"
    bpy.ops.render.render(write_still=True)
    depsgraph = bpy.context.evaluated_depsgraph_get()
    images.append({"id": index, "file_name": f"images/{name}", "width": width, "height": height, "xgpu": pose})
    for number, obj in enumerate(objects):
        box = bbox(obj, depsgraph)
        if box:
            annotations.append(
                {
                    "id": index * 10_000 + number,
                    "image_id": index,
                    "category_id": category_ids[category(obj)],
                    "bbox": box,
                    "area": round(box[2] * box[3], 2),
                    "iscrowd": 0,
                    "xgpu": {"object": obj.name},
                }
            )
    print(f"Synth:{index}", flush=True)

coco = {
    "info": {"description": "xgpu synthetic data", "seed": args["seed"], "images": [start, end]},
    "images": images,
    "annotations": annotations,
    "categories": [{"id": number, "name": name} for name, number in category_ids.items()],
}
with open(f"{OUT}/labels/coco_{start:06d}_{end:06d}.json", "w") as handle:
    json.dump(coco, handle)
