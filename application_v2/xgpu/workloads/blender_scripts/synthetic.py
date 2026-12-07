"""Runs inside Blender (never imported by the backend): synthetic training images of a scene.

The backend passes it to ``blender --python-expr`` after a line ``ARGS = {...}`` (see
``xgpu.workloads.blender_synthetic``). For every image index of the chunk it places a camera on a
sphere around the labelled objects and a sun, both drawn from ``random.Random(seed, index)`` -
so an image can be re-rendered elsewhere identically (result verification) - renders it and
labels it:

    <out>/images/img_<index>.png
    <out>/passes/img_<index>.exr          with segmentation: R = object id (0: none), G = depth
    <out>/labels/coco_<start>_<end>.json    COCO: images, annotations, categories

With ``segmentation`` (Cycles) the object index and depth passes are rendered too: each object's
annotation then has its visible pixels as COCO RLE ``segmentation``, the box around them (objects
hidden by others are cut, fully hidden ones get no annotation) and their pixel ``area``. Without
it, boxes come from the object's evaluated mesh vertices projected into the image (occlusion not
taken into account); that box is recorded in both cases as ``xgpu.projected_bbox``.

Domain randomisation, each off by default and drawn after the camera and sun (so enabling one
does not change the cameras): ``object_yaw_max`` turns each labelled object around the vertical
axis through its origin, ``material_variation`` tints each object's materials (hue, saturation,
value in front of every Principled BSDF Base Color, on per-object copies), ``random_background``
replaces the world with a random colour and strength, ``backgrounds`` (image index -> HDRI file,
picked by the backend from a dataset) with that HDRI at a random rotation and strength.

Object placement beyond yaw: ``object_scatter`` moves each labelled object up to that many scene
units on x and y, ``physics_drop`` lifts it, tumbles it at random and lets it fall (rigid bodies,
convex hulls) onto the scene's other meshes for ``DROP_FRAMES`` frames before the render. Every
annotation records the object's final pose (``xgpu.object_to_world``).

With ``keypoints`` the empties parented to a labelled object are its keypoints (named by their
custom property ``keypoint`` or their name): each annotation gets COCO ``keypoints`` [x, y, v],
occlusion (v=1) from the depth pass when there is one, and each category its ``keypoints`` names.

Each image also carries ``xgpu``: camera pose (camera-to-world, Blender convention: -Z forward),
pinhole intrinsics, the sun and whatever was randomised. Depth is the distance along the camera axis in scene units
(background: 1e10).
"""

import colorsys
import json
import math
import os
import random

import bpy
import numpy
from bpy_extras.object_utils import world_to_camera_view
from mathutils import Euler, Matrix, Vector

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


def keypoint_name(marker):
    """An empty's custom property ``keypoint``, else its name without Blender's .001 suffix."""
    return str(marker.get("keypoint") or marker.name.split(".")[0])


# Keypoints: empties parented (at any depth) to a labelled object. A category's keypoints are the
# names found on any of its objects, sorted; an object without one of them reports it as v=0.
markers = {}
if args.get("keypoints"):
    for obj in objects:
        markers[obj.name] = found = {}
        for child in sorted(obj.children_recursive, key=lambda c: c.name):
            if child.type == "EMPTY":
                found.setdefault(keypoint_name(child), child)
category_keypoints = {
    name: sorted({k for o in objects if category(o) == name for k in markers.get(o.name, {})}) for name in categories
}

corners = [(o, o.matrix_world @ Vector(corner)) for o in objects for corner in o.bound_box]
center = sum((corner for _, corner in corners), Vector()) / len(corners)
origins = {o.name: o.matrix_world.translation.copy() for o in objects}
sizes = {o.name: max((c - origins[o.name]).length for p, c in corners if p is o) for o in objects}
YAW = math.radians(args.get("object_yaw_max") or 0.0)
SCATTER = float(args.get("object_scatter") or 0.0)
PHYSICS = bool(args.get("physics_drop"))
if YAW or SCATTER or PHYSICS:
    # an object turning around its origin (and moved by at most the scatter on x and y) keeps
    # each corner within this distance of the center
    shift = SCATTER * math.sqrt(2)
    reach = [(origins[o.name] - center).length + shift + (corner - origins[o.name]).length for o, corner in corners]
else:
    reach = [(corner - center).length for _, corner in corners]
radius = max(reach) or 1.0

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

SEGMENTATION = bool(args.get("segmentation"))
PASSES = f"{OUT}/passes"
passes_slot = None
if SEGMENTATION:
    # Object index (id = position in ``objects`` + 1) and depth, written by the compositor
    # into one float EXR per image next to the rendered picture: R = id, G = depth.
    for number, obj in enumerate(objects, start=1):
        obj.pass_index = number
    for other in scene.objects:
        if other not in objects and other.type == "MESH":
            other.pass_index = 0  # background and unlabelled objects
    layer = bpy.context.view_layer
    layer.use_pass_z = True
    layer.use_pass_object_index = True
    scene.use_nodes = True
    tree = scene.node_tree
    layers = next((n for n in tree.nodes if n.type == "R_LAYERS"), None) or tree.nodes.new("CompositorNodeRLayers")
    if not any(n.type == "COMPOSITE" for n in tree.nodes):
        tree.links.new(layers.outputs["Image"], tree.nodes.new("CompositorNodeComposite").inputs["Image"])
    combine = tree.nodes.new("CompositorNodeCombineColor")
    combine.mode = "RGB"
    tree.links.new(layers.outputs["IndexOB"], combine.inputs["Red"])
    tree.links.new(layers.outputs["Depth"], combine.inputs["Green"])
    passes_out = tree.nodes.new("CompositorNodeOutputFile")
    passes_out.base_path = PASSES
    passes_out.format.file_format = "OPEN_EXR"
    passes_out.format.color_depth = "32"
    passes_out.format.exr_codec = "ZIP"
    tree.links.new(combine.outputs["Image"], passes_out.inputs[0])
    passes_slot = passes_out.file_slots[0]


poses = {o.name: o.matrix_world.copy() for o in objects}  # as modelled; yaw is applied on top

DROP_FRAMES = 100  # simulated frames of a physics drop (about 4 s at 24 fps: the objects settle)
if PHYSICS:
    # Rigid bodies: the labelled objects fall (convex hulls) onto the scene's other visible meshes.
    landing = [o for o in scene.objects if o.type == "MESH" and o not in objects and not o.hide_render]
    if not landing:
        raise SystemExit("physics_drop needs another mesh to land on (e.g. a ground plane)")
    if scene.rigidbody_world is None:
        with bpy.context.temp_override(scene=scene):
            bpy.ops.rigidbody.world_add()
    for obj, kind, shape in [(o, "ACTIVE", "CONVEX_HULL") for o in objects] + [(o, "PASSIVE", "MESH") for o in landing]:
        if obj.rigid_body is None:
            with bpy.context.temp_override(object=obj, active_object=obj, selected_objects=[obj]):
                bpy.ops.rigidbody.object_add(type=kind)
        obj.rigid_body.type, obj.rigid_body.collision_shape = kind, shape
    scene.frame_start = 1


def drop():
    """Lets the placed objects fall: the simulation restarts from frame 1 and runs to DROP_FRAMES."""
    cache = scene.rigidbody_world.point_cache
    cache.frame_start, cache.frame_end = 1, DROP_FRAMES  # also marks the previous image's cache outdated
    for frame in range(1, DROP_FRAMES + 1):
        scene.frame_set(frame)

VARIATION = float(args.get("material_variation") or 0.0)
tints = {}  # object name -> Hue/Saturation/Value nodes in front of its Base Colors
if VARIATION:
    # Every labelled object gets its own copies of its materials (linked to the object, so
    # objects sharing a mesh or a material are tinted independently), with a Hue/Saturation/Value
    # node in front of each Principled BSDF's Base Color.
    for obj in objects:
        if not obj.material_slots:
            obj.data.materials.append(None)
        tints[obj.name] = nodes = []
        for slot in obj.material_slots:
            original = slot.material
            material = original.copy() if original else bpy.data.materials.new(f"xgpu_{obj.name}")
            if not material.use_nodes:
                material.use_nodes = True
                bsdf = next((n for n in material.node_tree.nodes if n.type == "BSDF_PRINCIPLED"), None)
                if bsdf is not None and original is not None:
                    bsdf.inputs["Base Color"].default_value = original.diffuse_color
            slot.link = "OBJECT"
            slot.material = material
            tree = material.node_tree
            for bsdf in [n for n in tree.nodes if n.type == "BSDF_PRINCIPLED"]:
                base = bsdf.inputs["Base Color"]
                hsv = tree.nodes.new("ShaderNodeHueSaturation")
                if base.is_linked:
                    tree.links.new(base.links[0].from_socket, hsv.inputs["Color"])
                else:
                    hsv.inputs["Color"].default_value = base.default_value
                tree.links.new(hsv.outputs["Color"], base)
                nodes.append(hsv)

HDRIS = args.get("backgrounds") or {}  # image index (str) -> local path of its HDRI
background = environment = mapping = None
if args.get("random_background") or HDRIS:
    world = scene.world.copy() if scene.world else bpy.data.worlds.new("xgpu_world")
    scene.world = world
    world.use_nodes = True
    tree = world.node_tree
    output = next((n for n in tree.nodes if n.type == "OUTPUT_WORLD"), None) or tree.nodes.new("ShaderNodeOutputWorld")
    background = tree.nodes.new("ShaderNodeBackground")
    tree.links.new(background.outputs["Background"], output.inputs["Surface"])  # replaces the scene's world
    if HDRIS:
        # HDRI around the scene, turned around the vertical axis: Generated coordinates -> Mapping
        environment = tree.nodes.new("ShaderNodeTexEnvironment")
        mapping = tree.nodes.new("ShaderNodeMapping")
        tree.links.new(tree.nodes.new("ShaderNodeTexCoord").outputs["Generated"], mapping.inputs["Vector"])
        tree.links.new(mapping.outputs["Vector"], environment.inputs["Vector"])
        tree.links.new(environment.outputs["Color"], background.inputs["Color"])


def randomise(rng, index):
    """Object placement, material tints and background for one image (each only when enabled).

    Per object: yaw, then the scatter shift, then the drop's tumble and lift - a setting that is
    off draws nothing, so the images of datasets without it stay the same."""
    drawn = {}
    if YAW or SCATTER or PHYSICS:
        for obj in objects:
            placed = {}
            turn = Matrix.Identity(4)
            shift = Vector((0.0, 0.0, 0.0))
            if YAW:
                yaw = rng.uniform(-YAW, YAW)
                turn = Matrix.Rotation(yaw, 4, "Z")
                drawn.setdefault("object_yaw", {})[obj.name] = math.degrees(yaw)
            if SCATTER:
                shift.x, shift.y = rng.uniform(-SCATTER, SCATTER), rng.uniform(-SCATTER, SCATTER)
                placed["shift"] = [shift.x, shift.y]
            if PHYSICS:
                tumble = Euler([rng.uniform(0.0, 2 * math.pi) for _ in range(3)])
                shift.z = rng.uniform(0.5, 1.5) * sizes[obj.name] + sizes[obj.name]  # clear of the ground
                turn = turn @ tumble.to_matrix().to_4x4()
                placed.update(tumble=[math.degrees(a) for a in tumble], lift=shift.z)
            pivot = poses[obj.name].translation
            obj.matrix_world = Matrix.Translation(pivot + shift) @ turn @ Matrix.Translation(-pivot) @ poses[obj.name]
            if placed:
                drawn.setdefault("object_placement", {})[obj.name] = placed
    if tints:
        drawn["material_tint"] = {}
        for obj in objects:
            hue = 0.5 + rng.uniform(-VARIATION, VARIATION) / 2
            saturation = max(0.0, rng.uniform(1 - VARIATION, 1 + VARIATION))
            value = max(0.0, rng.uniform(1 - VARIATION / 2, 1 + VARIATION / 2))
            for node in tints[obj.name]:
                node.inputs["Hue"].default_value = hue
                node.inputs["Saturation"].default_value = saturation
                node.inputs["Value"].default_value = value
            drawn["material_tint"][obj.name] = {"hue": hue, "saturation": saturation, "value": value}
    if environment is not None:
        # the HDRI itself was picked by the backend (only the chosen files are downloaded)
        path = HDRIS[str(index)]
        environment.image = bpy.data.images.load(path, check_existing=True)
        rotation = rng.uniform(0.0, 2 * math.pi)
        mapping.inputs["Rotation"].default_value = (0.0, 0.0, rotation)
        background.inputs["Strength"].default_value = rng.uniform(*args["background_strength"])
        drawn["background"] = {
            "hdri": os.path.basename(path),
            "rotation_z": math.degrees(rotation),
            "strength": background.inputs["Strength"].default_value,
        }
    elif background is not None:
        color = colorsys.hsv_to_rgb(rng.random(), rng.uniform(0.0, 0.6), rng.uniform(0.05, 1.0))
        background.inputs["Color"].default_value = (*color, 1.0)
        background.inputs["Strength"].default_value = rng.uniform(*args["background_strength"])
        drawn["background"] = {"color": list(color), "strength": background.inputs["Strength"].default_value}
    return drawn


def read_passes(path):
    """(object ids, depth) of a passes EXR: its R and G channels, rows top to bottom."""
    image = bpy.data.images.load(path)
    try:
        pixels = numpy.empty(width * height * 4, dtype=numpy.float32)
        image.pixels.foreach_get(pixels)
    finally:
        bpy.data.images.remove(image)
    pixels = pixels.reshape(height, width, 4)[::-1]
    return numpy.rint(pixels[:, :, 0]).astype(numpy.int32), pixels[:, :, 1]


def keypoints(obj, depsgraph, depth):
    """COCO ``keypoints`` [x, y, v, ...] of the object's category and how many are labelled.

    v=2 visible, v=1 in the frame but behind something (known only with the depth pass),
    v=0 outside the frame, behind the camera or not on this object (x = y = 0)."""
    values, labelled = [], 0
    tolerance = 0.01 * radius  # markers sit on the surface; the depth pass is per pixel
    for name in category_keypoints[category(obj)]:
        marker = markers[obj.name].get(name)
        point = None
        if marker is not None:
            point = world_to_camera_view(scene, camera, marker.evaluated_get(depsgraph).matrix_world.translation)
        if point is None or point.z <= 0 or not (0.0 <= point.x < 1.0 and 0.0 <= point.y < 1.0):
            values += [0, 0, 0]
            continue
        x, y = point.x * width, (1.0 - point.y) * height
        visibility = 2
        if depth is not None and point.z > depth[min(int(y), height - 1), min(int(x), width - 1)] + tolerance:
            visibility = 1
        values += [round(x, 2), round(y, 2), visibility]
        labelled += 1
    return values, labelled


def rle(mask):
    """COCO uncompressed RLE: run lengths over the column-major mask, starting with zeros."""
    flat = mask.flatten(order="F").astype(numpy.uint8)
    edges = numpy.concatenate(([0], numpy.flatnonzero(numpy.diff(flat)) + 1, [flat.size]))
    counts = numpy.diff(edges).tolist()
    if flat[0]:
        counts = [0, *counts]
    return {"size": [height, width], "counts": counts}


def visible(ids, number):
    """(bbox, area, segmentation) of the pixels showing object ``number``, or None."""
    mask = ids == number
    area = int(mask.sum())
    if not area:
        return None
    rows, columns = numpy.nonzero(mask)
    x0, y0 = int(columns.min()), int(rows.min())
    box = [x0, y0, int(columns.max()) - x0 + 1, int(rows.max()) - y0 + 1]
    return box, area, rle(mask)


def filling_distance(lens):
    """Camera distance at which the labelled objects' bounding sphere just fills the frame
    (its narrower side; the sensor width spans the wider side - sensor fit AUTO)."""
    narrow = camera.data.sensor_width / 2 * min(width, height) / max(width, height)
    return radius / math.sin(math.atan(narrow / lens))


def place(rng, index):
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
    randomised = randomise(rng, index)  # drawn after the camera and sun: datasets without it stay the same
    if PHYSICS:
        drop()
    bpy.context.view_layer.update()
    focal_px = camera.data.lens * max(width, height) / camera.data.sensor_width  # sensor fit AUTO
    return {
        "camera_to_world": [list(row) for row in camera.matrix_world],
        "intrinsics": [[focal_px, 0.0, width / 2], [0.0, focal_px, height / 2], [0.0, 0.0, 1.0]],
        "lens_mm": camera.data.lens,
        "sun": {"rotation_euler": list(sun.rotation_euler), "strength": sun.data.energy},
        **randomised,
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
    pose = place(random.Random(args["seed"] * 1_000_003 + index), index)
    name = f"img_{index:06d}"
    scene.render.filepath = f"{OUT}/images/{name}.png"
    if passes_slot is not None:
        passes_slot.path = f"{name}_"  # the compositor appends the frame number
    bpy.ops.render.render(write_still=True)
    record = {"id": index, "file_name": f"images/{name}.png", "width": width, "height": height, "xgpu": pose}
    ids = depth = None
    if passes_slot is not None:
        passes = f"{PASSES}/{name}.exr"
        os.replace(f"{PASSES}/{name}_{scene.frame_current:04d}.exr", passes)
        record["xgpu"]["passes"] = f"passes/{name}.exr"
        ids, depth = read_passes(passes)
    images.append(record)
    depsgraph = bpy.context.evaluated_depsgraph_get()
    for number, obj in enumerate(objects, start=1):
        projected = bbox(obj, depsgraph)
        placed = obj.evaluated_get(depsgraph).matrix_world  # after yaw, scatter and the drop
        annotation = {
            "xgpu": {
                "object": obj.name,
                "projected_bbox": projected,
                "object_to_world": [list(row) for row in placed],
            }
        }
        if markers:
            annotation["keypoints"], annotation["num_keypoints"] = keypoints(obj, depsgraph, depth)
        if ids is not None:
            found = visible(ids, number)
            if found is None:
                continue  # hidden behind other objects or outside the frame
            box, area, segmentation = found
            annotation.update(bbox=box, area=area, segmentation=segmentation)
        elif projected:
            annotation.update(bbox=projected, area=round(projected[2] * projected[3], 2))
        else:
            continue
        annotations.append(
            {
                "id": index * 10_000 + number,
                "image_id": index,
                "category_id": category_ids[category(obj)],
                "iscrowd": 0,
                **annotation,
            }
        )
    print(f"Synth:{index}", flush=True)

coco = {
    "info": {"description": "xgpu synthetic data", "seed": args["seed"], "images": [start, end]},
    "images": images,
    "annotations": annotations,
    "categories": [
        {"id": number, "name": name, **({"keypoints": category_keypoints[name], "skeleton": []} if markers else {})}
        for name, number in category_ids.items()
    ],
}
with open(f"{OUT}/labels/coco_{start:06d}_{end:06d}.json", "w") as handle:
    json.dump(coco, handle)
