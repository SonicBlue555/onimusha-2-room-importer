"""Onimusha 2 room import (SonicBlue).

One operator, one file: select the room's ROOMxxx.DAT.  The DAT is the source
for the cut cameras, the IPU background fields (decoded with FFmpeg), the cut
timeline and the room collision meshes (type-0x05 block, hidden by default).
The extracted model/collision OBJs are optional extras.

    File > Import > Onimusha 2 Room...
"""

bl_info = {
    "name": "Onimusha 2 Room",
    "author": "SonicBlue",
    "version": (0, 9, 6),
    "blender": (4, 2, 0),
    "location": "File > Import > Onimusha 2 Room...",
    "description": "Import Onimusha 2 cut cameras, renderable IPU backdrops and "
                   "the room collision from ROOMxxx.DAT via a room picker "
                   "(game folder, by stage)",
    "category": "Import-Export",
}

import json
import math
import os
import shutil
import struct
import subprocess
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import bpy
from bpy.props import (BoolProperty, EnumProperty, FloatProperty, IntProperty,
                       StringProperty)
from bpy_extras.io_utils import ImportHelper
from mathutils import Matrix, Vector

ROOT_PREFIX = "Onimusha 2"
PLANE_W, PLANE_H = 4.0, 3.0          # 4:3 display of the 512x448 plates
GAP_X, GAP_Z = 4.6, 3.5
BACKDROP_DISTANCE = 50.0             # behind the room collision, in metres
DAT_CAM_01 = struct.pack("<2f", 0.0, 1.0)
IPUM = b"ipum"
FIELD_CACHE_VERSION = 4


def game_to_blender(v):
    # Game world is Y-up (mm); Blender is Z-up (m).
    return Vector((v[0], -v[2], v[1])) / 1000.0


def dat_collision_packages(data):
    """Collision meshes from the room's type-0x05 block.

    The block's directory holds camera table, collision A and collision B
    section offsets (data starts 0x10 after the value).  A package is:
    u32 nverts, u32 ntris, u32 0, bbox 6 floats; vec3 verts; 20-byte triangles
    (u16 a, b, c, flags, normal xyz).  Returns [(label, verts, tris)].
    """
    for off in range(0, len(data) - 0x50, 0x800):
        typ, size = struct.unpack_from("<2I", data, off)
        if typ != 0x05 or size < 0x50 or off + size > len(data):
            continue
        _cam, coll_a, coll_b = struct.unpack_from("<3I", data, off + 0x18)
        packages = []
        for label, pos in (("A", coll_a), ("B", coll_b)):
            if pos == 0xFFFFFFFF:
                continue
            at = pos + 0x10
            if at + 0x24 > size:
                packages = []
                break
            nv, nt, _flags = struct.unpack_from("<3I", data, off + at)
            if (not 0 < nv <= 20000 or not 0 < nt <= 60000
                    or at + 0x24 + 12 * nv + 20 * nt > size):
                packages = []
                break
            base = off + at + 0x24
            verts = [struct.unpack_from("<3f", data, base + 12 * i)
                     for i in range(nv)]
            tris = []
            for i in range(nt):
                a, b, c, _flags = struct.unpack_from("<4H", data,
                                                     base + 12 * nv + 20 * i)
                if max(a, b, c) >= nv:
                    tris = []
                    break
                tris.append((a, b, c))
            if not tris:
                packages = []
                break
            packages.append((label, verts, tris))
        if packages:
            return packages
    return []


def import_collision(room, packages, collection):
    for label, verts, tris in packages:
        mesh = bpy.data.meshes.new(f"{room} Collision {label}")
        mesh.from_pydata([game_to_blender(v) for v in verts], [], tris)
        mesh.update()
        obj = bpy.data.objects.new(mesh.name, mesh)
        obj["oni_room"] = room
        obj["oni_collision"] = label
        if label == "A":                    # wall/floor collision: off by default
            obj.hide_viewport = True
            obj.hide_render = True
        collection.objects.link(obj)


def _camera_tables(buf):
    """Cut camera tables in buf: 40-byte records = pos, target, 0, 1, scale, vertical FOV.

    Only [0.0, 1.0] is fixed: ROOM000 uses scale 327680, ROOM002 1e6, other
    rooms 5e5 / 4e6 / per-cut values.  The last float is the camera's vertical
    FOV in degrees (the game's camera setup builds tan(fov/2) from it); the
    importer also uses that number as the cut's preview slot length in frames.
    Contiguous 40-byte runs are camera tables; a lone 1-record run counts when
    it is the only run (1-camera rooms).
    """
    entries = []
    size = len(buf)
    at = buf.find(DAT_CAM_01)
    while at >= 0:
        start = at - 24
        if start >= 0 and at + 16 <= size:
            vals = struct.unpack_from("<6f", buf, start)
            scale, fov = struct.unpack_from("<2f", buf, at + 8)
            if (all(math.isfinite(v) and abs(v) < 1e8 for v in vals)
                    and 1000.0 <= scale <= 5e7
                    and 0.5 <= fov <= 1200.0):
                entries.append((start, vals[:3], vals[3:6], fov))
        at = buf.find(DAT_CAM_01, at + 1)
    runs, cur = [], []
    for e in entries:
        if cur and e[0] == cur[-1][0] + 0x28:
            cur.append(e)
        else:
            if cur:
                runs.append(cur)
            cur = [e]
    if cur:
        runs.append(cur)
    tables = [run for run in runs if len(run) >= 2]
    if not tables and len(runs) == 1:
        tables = runs
    return tables


def dat_camera_entries(data):
    return _camera_tables(data)


def is_3d_room(fields):
    """True for the real-time 3D cave room (ROOM409): only narrow band patches."""
    return (bool(fields) and all(f.get("band") for f in fields)
            and max(f["band"] for f in fields) < 128)


def add_3d_cave(room, packages, collection):
    """Show the room's 3D cave set (the collision B mesh) as a solid shaded mesh."""
    pkg = next((p for p in packages if p[0] == "B"), packages[0] if packages else None)
    if pkg is None:
        return None
    _label, verts, tris = pkg
    mesh = bpy.data.meshes.new(f"{room} Cave")
    mesh.from_pydata([game_to_blender(v) for v in verts], [], tris)
    mesh.validate()
    mesh.update()
    obj = bpy.data.objects.new(f"{room} Cave", mesh)
    obj["oni_room"] = room
    obj["oni_cave"] = True
    mat = bpy.data.materials.get(f"{room} Cave Mat") or bpy.data.materials.new(f"{room} Cave Mat")
    mat.use_nodes = True
    nt = mat.node_tree
    nt.nodes.clear()
    out = nt.nodes.new("ShaderNodeOutputMaterial")
    em = nt.nodes.new("ShaderNodeEmission")
    geo = nt.nodes.new("ShaderNodeNewGeometry")
    dot = nt.nodes.new("ShaderNodeVectorMath")
    dot.operation = "DOT_PRODUCT"
    dot.inputs[1].default_value = (0.30, -0.52, 0.80)
    shade = nt.nodes.new("ShaderNodeMath")
    shade.operation = "MULTIPLY_ADD"
    shade.inputs[1].default_value = 0.45
    shade.inputs[2].default_value = 0.60
    col = nt.nodes.new("ShaderNodeVectorMath")
    col.operation = "SCALE"
    col.inputs[0].default_value = (0.62, 0.50, 0.68)
    nt.links.new(geo.outputs["Normal"], dot.inputs[0])
    nt.links.new(dot.outputs["Value"], shade.inputs[0])
    nt.links.new(shade.outputs["Value"], col.inputs["Scale"])
    nt.links.new(col.outputs["Vector"], em.inputs["Color"])
    nt.links.new(em.outputs["Emission"], out.inputs["Surface"])
    mesh.materials.append(mat)
    collection.objects.link(obj)
    return obj


def dat_has_cameras(path):
    """Fast mmap check whether a DAT carries a cut-camera table (for the picker)."""
    import mmap
    try:
        with open(path, "rb") as fp:
            if os.fstat(fp.fileno()).st_size < 0x30:
                return False
            mm = mmap.mmap(fp.fileno(), 0, access=mmap.ACCESS_READ)
            try:
                return bool(_camera_tables(mm))
            finally:
                mm.close()
    except (OSError, ValueError):
        return False


def _camera_cache_path():
    return Path(tempfile.gettempdir()) / "oni2_import" / "camera_scan.json"


def _load_camera_cache():
    try:
        data = json.loads(_camera_cache_path().read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_camera_cache(cache):
    try:
        path = _camera_cache_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(cache), encoding="utf-8")
    except OSError:
        pass


def _dat_has_cameras_cached(path, cache, dirty):
    try:
        st = path.stat()
    except OSError:
        return False
    key = str(path)
    row = cache.get(key)
    if row and row[0] == st.st_size and row[1] == st.st_mtime_ns:
        return bool(row[2])
    has = dat_has_cameras(path)
    cache[key] = [st.st_size, st.st_mtime_ns, has]
    dirty[0] = True
    return has


# --- embedded IPU extraction -------------------------------------------------

def find_ipu_chunks(data):
    """Return [(offset, index, flag, size, width, height)] for real IPU chunks.

    index/flag come from the 16-byte frame record in front of animated field
    frames; stills (512x448) have no such record (index is None).  Other
    sizes are partial layers/overlays.
    """
    chunks = []
    at = data.find(IPUM)
    while at >= 0:
        if at + 12 <= len(data):
            size = struct.unpack_from("<I", data, at + 4)[0]
            if 0x100 <= size <= 0x300000:
                width, height = struct.unpack_from("<2H", data, at + 8)
                index = flag = None
                if at >= 16:
                    s0, s1, s2 = struct.unpack_from("<3I", data, at - 16)
                    i, f = struct.unpack_from("<2H", data, at - 4)
                    if (s0 == s1 == s2 and 0x100 <= s0 <= 0x200000
                            and f in (0, 1) and i < 100000):
                        index, flag = i, f
                chunks.append((at, index, flag, size, width, height))
        at = data.find(IPUM, at + 4)
    return chunks


# --- compressed type-0x86 IPU pack decoder (Huffman tree + token streams) ---

def _build_huff_tree(data, pos):
    table = [0] * 1024
    st = {"p": pos, "buf": 0, "cnt": 0}

    def bit():
        if st["cnt"] == 0:
            st["buf"] = struct.unpack_from("<I", data, st["p"])[0]
            st["p"] += 4
            st["cnt"] = 32
        b = st["buf"] & 1
        st["buf"] >>= 1
        st["cnt"] -= 1
        return b

    t1 = 0

    def build():
        nonlocal t1
        if bit() == 1:
            if t1 >= 512:
                raise ValueError("tree overflow")
            idx = t1
            t1 += 1
            a = build()
            b = build()
            table[2 * idx] = a
            table[2 * idx + 1] = b
            return idx
        v = 0
        for _ in range(9):
            v = (v << 1) | bit()
        return -v

    build()
    return table, st["p"]


def _huff_lookup(table, bits=16):
    """Flat 2^bits prefix table: entry = (symbol << 5) | code_length, 0 = longer code."""
    leaves = []
    stack = [(0, 0, 0)]
    while stack:
        p, code, d = stack.pop()
        for b in (0, 1):
            val = table[2 * p + b]
            c = code | (b << d)
            if val <= 0:
                leaves.append((d + 1, c, -val))
            else:
                stack.append((val, c, d + 1))
    size = 1 << bits
    tab = [0] * size
    for d, c, v in leaves:
        if d <= bits:
            entry = (v << 5) | d
            for x in range(c, size, 1 << d):
                tab[x] = entry
    return tab, size - 1


def _decode_86_stream(data, pos, table, tab, mask, out, n, max_out):
    p = pos + 4
    buf = 0
    nbits = 0
    for _ in range(n):
        while True:
            if nbits == 0:
                buf = struct.unpack_from("<I", data, p)[0]
                p += 4
                nbits = 32
            entry = tab[buf & mask]
            if entry == 0:
                # code longer than the lookup table: walk the tree bit by bit
                code = 0
                while True:
                    if nbits == 0:
                        buf = struct.unpack_from("<I", data, p)[0]
                        p += 4
                        nbits = 32
                    b = buf & 1
                    buf >>= 1
                    nbits -= 1
                    val = table[code + b]
                    if val <= 0:
                        v = -val
                        break
                    code = val * 2
                break
            d = entry & 31
            if d > nbits:
                buf |= struct.unpack_from("<I", data, p)[0] << nbits
                p += 4
                nbits += 32
                continue
            v = entry >> 5
            buf >>= d
            nbits -= d
            break
        if v < 0x100:
            out.append(v)
        else:
            length = v - 0xfe
            if nbits < 4:
                buf |= struct.unpack_from("<I", data, p)[0] << nbits
                p += 4
                nbits += 32
            nb = buf & 15
            buf >>= 4
            nbits -= 4
            if nbits < nb:
                buf |= struct.unpack_from("<I", data, p)[0] << nbits
                p += 4
                nbits += 32
            dist = (1 << nb) | (buf & ((1 << nb) - 1))
            buf >>= nb
            nbits -= nb
            si = len(out) - dist
            if si < 0 or dist <= 0:
                raise ValueError("bad dist")
            if dist >= length * 2:
                out += out[si:si + length * 2]
            else:
                for _ in range(length):
                    out.append(out[si])
                    out.append(out[si + 1])
                    si += 2
            if len(out) > max_out:
                raise ValueError("cap")
    return p


def decode_packed_block(data, base):
    """Decode a compressed type-0x86 block (IPU frame pack) at 0x800-aligned base."""
    _typ, comp_size, _f2, _f3, out_size, tree_len, _f6, _f7 = struct.unpack_from("<8I", data, base)
    if not (0x20 <= tree_len < comp_size <= 0x2000000 and 0x100 <= out_size <= 0x2000000):
        return None
    try:
        table, _pos = _build_huff_tree(data, base + 0x20)
        tab, mask = _huff_lookup(table)
    except (struct.error, ValueError):
        return None
    pos = base + 0x20 + tree_len
    limit = base + comp_size + 0x20
    out = bytearray()
    while len(out) < out_size and pos + 4 <= limit:
        n = struct.unpack_from("<I", data, pos)[0]
        if n == 0:
            break
        try:
            endpos = _decode_86_stream(data, pos, table, tab, mask, out, n, out_size + 4096)
        except (struct.error, ValueError):
            break
        if endpos <= pos:
            break
        pos = endpos
    return bytes(out) if len(out) >= 0x100 else None


def find_packed_ipu(data):
    """Decoded byte blobs of the room's compressed 0x86 IPU packs."""
    blobs = []
    for off in range(0, len(data) - 0x50, 0x800):
        if struct.unpack_from("<I", data, off)[0] != 0x86:
            continue
        blob = decode_packed_block(data, off)
        if blob is not None:
            blobs.append(blob)
    return blobs


def classify_ipu(chunks):
    """Split IPU chunks by header: 512x448 stills and 512x224 animated fields.

    A still is {"offset", "size"}.  A sequence is {"offset", "frames",
    "after"}: "after" is the index of the still it directly follows in the
    file (a view's still preview comes right before its animated version).
    Indexed frames restart at index 0 for every sequence.  Other sizes
    (512x176, 128x64, ... layers/overlays) are ignored.
    """
    stills, seqs = [], []
    cur = None
    pending = None
    for at, index, _flag, size, width, height in chunks:
        if (width, height) == (512, 448) and index is None:
            if cur:
                seqs.append(cur)
                cur = None
            pending = len(stills)
            stills.append({"offset": at, "size": size})
        elif (width, height) == (512, 224) and index is not None:
            if cur is not None and index == 0:
                seqs.append(cur)
                cur = None
            if cur is None:
                cur = {"offset": at, "frames": [], "after": pending}
                pending = None
            cur["frames"].append({"offset": at, "size": size})
        else:
            if cur:
                seqs.append(cur)
                cur = None
    if cur:
        seqs.append(cur)
    return stills, seqs


def classify_bands(chunks):
    """Full-width partial-height strips (512 x h) used as stretched backdrops.

    Phantom Realm rooms (ROOM805A/820A/858/867) and ROOM409 keep their scene as
    512-wide bands of other heights (e.g. 512x160 arena floor loop, 512x144
    chamber loop, 512x80 mist strip) instead of 512x448 stills; the game
    stretches them over the 4:3 frame.  Returns seq entries (tallest first)
    flagged with their "band" height.
    """
    groups = {}
    for at, _index, _flag, size, width, height in chunks:
        if width != 512 or height in (448, 224) or height < 48:
            continue
        groups.setdefault(height, []).append({"offset": at, "size": size})
    return [{"frames": groups[h], "after": None, "band": h}
            for h in sorted(groups, reverse=True) if groups[h]]


def decode_ipu(data, start, size, dest, ffmpeg, tmpdir, scale="448"):
    end = min(len(data), start + max(size + 0x20, 0x20))
    # parent/stem keeps concurrent frames from different groups apart
    tmp = tmpdir / f"{dest.parent.name}_{dest.stem}.ipu"
    tmp.write_bytes(data[start:end])
    cmd = [ffmpeg, "-hide_banner", "-loglevel", "error", "-y", "-f", "ipu",
           "-i", str(tmp)]
    if scale:
        cmd += ["-vf", f"scale=512:{scale}:flags=neighbor"]   # 512x224 fields -> 512x448
    cmd += ["-frames:v", "1", "-q:v", "2", str(dest)]
    try:
        result = subprocess.run(cmd, capture_output=True)
    except OSError:
        return False
    finally:
        try:
            tmp.unlink()
        except OSError:
            pass
    return result.returncode == 0 and dest.is_file() and dest.stat().st_size > 0


def fields_from_paths(stills, seqs):
    """Registry fields: stills are group 0 (f00, f01, ...), sequences g01+."""
    fields = []
    for i, path in enumerate(stills):
        fields.append({"group": 0, "index": i, "still": True,
                       "frames": [Path(path)]})
    for j, entry in enumerate(seqs):
        frames = [Path(p) for p in entry["frames"] if Path(p).is_file()]
        if frames:
            field = {"group": j + 1, "index": 0, "still": False,
                     "frames": frames, "after": entry.get("after")}
            if entry.get("band"):
                field["band"] = entry["band"]
            fields.append(field)
    return fields


def extract_fields(dat_path, data, ffmpeg, jobs=6):
    """Decode 512x448 stills and 512x224 animated fields into a cache."""
    root = Path(tempfile.gettempdir()) / "oni2_import" / f"{dat_path.stem.upper()}_{len(data):x}" / "fields"
    manifest_path = root / "manifest.json"
    try:
        sig = [dat_path.stat().st_size, dat_path.stat().st_mtime_ns,
               FIELD_CACHE_VERSION]
    except OSError:
        sig = [len(data), 0, FIELD_CACHE_VERSION]

    if manifest_path.is_file():
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            if manifest.get("sig") == sig:
                stills = manifest["stills"]
                seqs = manifest["seqs"]
                if (all(Path(p).is_file() for p in stills) and
                        all(Path(p).is_file() for s in seqs
                            for p in s["frames"])):
                    return fields_from_paths(stills, seqs), None
        except Exception:
            pass

    chunks = find_ipu_chunks(data)
    stills, seqs = classify_ipu(chunks) if chunks else ([], [])
    source = data
    if not stills and not seqs:
        # Band-only rooms (Phantom Realm / ROOM409): 512-wide partial-height strips.
        seqs = classify_bands(chunks) if chunks else []
        if not seqs:
            # Rooms without raw IPU chunks keep their frames in the compressed
            # type-0x86 IPU pack (e.g. ROOM200-204 in STAGE2 store their 512x448 stills there).
            for blob in find_packed_ipu(data):
                pchunks = find_ipu_chunks(blob)
                if not pchunks:
                    continue
                pstills, pseqs = classify_ipu(pchunks)
                if pstills or pseqs:
                    source, stills, seqs = blob, pstills, pseqs
                    break
                pbands = classify_bands(pchunks)
                if pbands:
                    source, stills, seqs = blob, [], pbands
                    break
    if not stills and not seqs:
        return [], "No IPU backgrounds in this DAT"
    if not (shutil.which(ffmpeg) or Path(ffmpeg).is_file()):
        return [], f"FFmpeg not found: {ffmpeg}"

    if root.exists():
        shutil.rmtree(root, ignore_errors=True)
    still_dir = root / "stills"
    still_dir.mkdir(parents=True, exist_ok=True)
    still_paths = [still_dir / f"s{i:03d}.jpg" for i in range(len(stills))]
    tasks = [(s["offset"], s["size"], p, None) for s, p in zip(stills, still_paths)]
    seq_paths = []
    for j, seq in enumerate(seqs):
        folder = root / f"seq{j + 1:02d}"
        folder.mkdir(parents=True, exist_ok=True)
        paths = [folder / f"{k:03d}.jpg" for k in range(len(seq["frames"]))]
        scale = None if seq.get("band") else "448"    # bands keep native height
        for chunk, dest in zip(seq["frames"], paths):
            tasks.append((chunk["offset"], chunk["size"], dest, scale))
        seq_paths.append(paths)
    tmpdir = Path(tempfile.mkdtemp(prefix="oni2_ipu_"))
    try:
        with ThreadPoolExecutor(max_workers=max(1, jobs)) as pool:
            results = list(pool.map(
                lambda t: decode_ipu(source, t[0], t[1], t[2], ffmpeg, tmpdir, t[3]),
                tasks))
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)
    if not any(results):
        return [], "IPU decode failed; check the FFmpeg path/build"

    manifest = {"dat": str(dat_path), "sig": sig, "stills": [], "seqs": []}
    k = len(stills)
    manifest["stills"] = [str(p) for p, ok in zip(still_paths, results[:k]) if ok]
    for seq, paths in zip(seqs, seq_paths):
        ok_paths = [p for p, ok in zip(paths, results[k:k + len(paths)]) if ok]
        k += len(paths)
        if ok_paths:
            entry = {"frames": [str(p) for p in ok_paths],
                     "after": seq.get("after")}
            if seq.get("band"):
                entry["band"] = seq["band"]
            manifest["seqs"].append(entry)
    manifest_path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    return fields_from_paths(manifest["stills"], manifest["seqs"]), None


# --- Blender helpers -------------------------------------------------------

def load_image(path, pack):
    img = bpy.data.images.load(str(path), check_existing=True)
    img.colorspace_settings.name = "sRGB"
    if pack:
        try:
            img.pack()
        except Exception:
            pass
    return img


def emissive_material(name, image, sequence=False, frames=1):
    mat = bpy.data.materials.new(name)
    mat.use_nodes = True
    nodes = mat.node_tree.nodes
    nodes.clear()
    out = nodes.new("ShaderNodeOutputMaterial")
    emit = nodes.new("ShaderNodeEmission")
    tex = nodes.new("ShaderNodeTexImage")
    tex.image = image
    tex.interpolation = "Closest"
    if sequence:
        tex.image_user.frame_duration = frames
        tex.image_user.frame_start = 1
        tex.image_user.frame_offset = -1   # files are 000..N-1 (see make_background_material)
        tex.image_user.use_cyclic = True
        tex.image_user.use_auto_refresh = True
    mat.node_tree.links.new(tex.outputs["Color"], emit.inputs["Color"])
    mat.node_tree.links.new(emit.outputs["Emission"], out.inputs["Surface"])
    return mat


def make_background_material(name, image, frames, shot_start):
    """Per-cut backdrop material with its own sequence phase."""
    mat = bpy.data.materials.new(name)
    mat.use_nodes = True
    nodes = mat.node_tree.nodes
    nodes.clear()
    out = nodes.new("ShaderNodeOutputMaterial")
    emit = nodes.new("ShaderNodeEmission")
    tex = nodes.new("ShaderNodeTexImage")
    tex.image = image
    tex.interpolation = "Closest"
    tex.extension = "CLIP"
    # Blender applies frame_offset after the cyclic wrap, so the only valid
    # offset for files numbered 000..N-1 is -1; the cut's first frame is the
    # sequence's frame_start so frame 000 plays on it.
    tex.image_user.frame_duration = frames
    tex.image_user.frame_start = shot_start + 1
    tex.image_user.frame_offset = -1
    tex.image_user.use_cyclic = frames > 1
    tex.image_user.use_auto_refresh = True
    mat.node_tree.links.new(tex.outputs["Color"], emit.inputs["Color"])
    mat.node_tree.links.new(emit.outputs["Emission"], out.inputs["Surface"])
    return mat


def make_quad_mesh(name):
    """1x1 camera-space plate, normal +Z, explicit UVs."""
    mesh = bpy.data.meshes.new(name)
    mesh.from_pydata([(-0.5, -0.5, 0), (0.5, -0.5, 0),
                      (0.5, 0.5, 0), (-0.5, 0.5, 0)], [], [(0, 1, 2, 3)])
    mesh.update()
    uv = mesh.uv_layers.new(name="UVMap")
    for loop, uvc in zip(uv.data, ((0, 0), (1, 0), (1, 1), (0, 1))):
        loop.uv = uvc
    return mesh


def make_plane(name, image, location, sequence=False, frames=1, pack=True):
    mesh = bpy.data.meshes.new(name)
    mesh.from_pydata(
        [(-PLANE_W / 2, -PLANE_H / 2, 0), (PLANE_W / 2, -PLANE_H / 2, 0),
         (PLANE_W / 2, PLANE_H / 2, 0), (-PLANE_W / 2, PLANE_H / 2, 0)],
        [], [(0, 1, 2, 3)])
    mesh.uv_layers.new()
    mat = emissive_material(name, image, sequence, frames)
    mesh.materials.append(mat)
    obj = bpy.data.objects.new(name, mesh)
    obj.location = location
    obj.rotation_euler = (math.pi / 2, 0.0, 0.0)   # vertical, facing -Y
    obj.hide_select = True
    return obj


def sequence_image(first_path, frames):
    img = bpy.data.images.load(str(first_path), check_existing=True)
    img.colorspace_settings.name = "sRGB"
    try:
        img.source = "SEQUENCE"
        img.reload()
    except Exception:
        pass
    return img


def field_image(room, field, pack):
    """One image datablock per field, named for the room (clean re-import)."""
    frames = field["frames"]
    name = (f"{room}_g{field['group']:02d}"
            + (f"_f{field['index']:02d}" if field["still"] else ""))
    if len(frames) == 1:
        img = load_image(frames[0], pack)
    else:
        img = sequence_image(frames[0], len(frames))
    if not img.name.startswith(f"{room}_"):
        img.name = name
    return img


def set_curve_interpolation(obj, paths, mode):
    try:
        action = obj.animation_data.action
        fcurves = []
        if hasattr(action, "fcurves"):
            fcurves = list(action.fcurves)
        else:
            for layer in action.layers:
                for strip in layer.strips:
                    for bag in strip.channelbags:
                        fcurves.extend(bag.fcurves)
        for fc in fcurves:
            if fc.data_path in paths:
                for kp in fc.keyframe_points:
                    kp.interpolation = mode
    except Exception:
        pass


def remove_collection(coll):
    for child in list(coll.children):
        remove_collection(child)
    for obj in list(coll.objects):
        data = obj.data
        bpy.data.objects.remove(obj, do_unlink=True)
        if data is not None and getattr(data, "users", 0) == 0:
            if isinstance(data, bpy.types.Mesh):
                bpy.data.meshes.remove(data)
            elif isinstance(data, bpy.types.Camera):
                bpy.data.cameras.remove(data)
    bpy.data.collections.remove(coll)


def clear_startup_scene():
    """Remove the factory Cube/Light/Camera, but only in an untouched scene."""
    names = {obj.name for obj in bpy.data.objects}
    if names and names <= {"Cube", "Light", "Camera"}:
        for obj in list(bpy.data.objects):
            data = obj.data
            bpy.data.objects.remove(obj, do_unlink=True)
            if data is not None and getattr(data, "users", 0) == 0:
                if isinstance(data, bpy.types.Mesh):
                    bpy.data.meshes.remove(data)
                elif isinstance(data, bpy.types.Camera):
                    bpy.data.cameras.remove(data)
                elif isinstance(data, bpy.types.Light):
                    bpy.data.lights.remove(data)
        return True
    return False


def purge_room(scene, room):
    doomed = [coll for coll in bpy.data.collections
              if (coll.name == f"{ROOT_PREFIX} {room}"
                  or coll.name.startswith(f"{ROOT_PREFIX} {room}."))]
    for coll in doomed:
        remove_collection(coll)
    for marker in [m for m in scene.timeline_markers
                   if m.name.startswith(f"{room} ")]:
        scene.timeline_markers.remove(marker)
    for img in list(bpy.data.images):
        if img.name.startswith(f"{room}_") and img.users == 0:
            bpy.data.images.remove(img)
    for mat in list(bpy.data.materials):
        if mat.name.startswith(f"{room}_") and mat.users == 0:
            bpy.data.materials.remove(mat)


def import_objs(folder, collection, collision_only, prefix=""):
    paths = sorted(folder.glob("*.obj"))
    if collision_only:
        paths = [p for p in paths if p.stem.lower().startswith("collision")] or paths
    before = set(bpy.data.objects)
    for path in paths:
        try:
            bpy.ops.wm.obj_import(filepath=str(path), forward_axis="NEGATIVE_Z",
                                  up_axis="Y", global_scale=1.0)
        except Exception:
            continue
    for obj in set(bpy.data.objects) - before:
        for coll in list(obj.users_collection):
            coll.objects.unlink(obj)
        collection.objects.link(obj)
        obj.hide_select = False
        if prefix:
            obj.name = f"{prefix} {obj.name}"
    return len(paths)


MATCH_MIN = 0.45      # thumbnail gradient NCC needed to claim an animated view


def image_signature(path, sw=32, sh=28):
    """Mean-normalised thumbnail gradient magnitude (unit norm) for view matching.

    Gradients ignore rain/fog brightness shifts and reject smooth effect
    animations (lens flares) that only resemble a still's glow.
    """
    try:
        import numpy as np
    except Exception:
        return None
    img = None
    try:
        img = bpy.data.images.load(str(path), check_existing=False)
        img.colorspace_settings.name = "sRGB"
        w, h = img.size
        if w < sw or h < sh:
            return None
        buf = np.empty(w * h * 4, dtype=np.float32)
        img.pixels.foreach_get(buf)
        gray = buf.reshape(h, w, 4)[:, :, :3].mean(axis=2)
        bw, bh = w // sw, h // sh
        small = gray[:bh * sh, :bw * sw].reshape(sh, bh, sw, bw).mean(axis=(1, 3))
        gx = small[:-1, 1:] - small[:-1, :-1]
        gy = small[1:, :-1] - small[:-1, :-1]
        mag = np.sqrt(gx * gx + gy * gy)
        mag = mag - mag.mean()
        norm = float(np.sqrt((mag * mag).sum()))
        return mag / norm if norm > 1e-6 else None
    except Exception:
        return None
    finally:
        if img is not None:
            bpy.data.images.remove(img)


def build_views(stills, seqs):
    """Group stills and animated sequences into room views.

    A sequence directly after a still in the IPU stream is that view's
    animation; if the two do not look alike, or the sequence is not next to
    a still (e.g. stored before the stills block), it is matched to the
    best-looking still that has no animation yet.  Unmatched sequences stay
    as their own animated views.  Returns [(still or None, seq or None)].
    """
    attached, orphans = {}, []
    for seq in seqs:
        i = seq.get("after")
        if isinstance(i, int) and 0 <= i < len(stills) and i not in attached:
            attached[i] = seq
        else:
            orphans.append(seq)
    if stills and (attached or orphans):
        still_sig = [image_signature(s["frames"][0]) for s in stills]
        seq_sig = {}

        def sig(seq):
            key = field_key(seq)
            if key not in seq_sig:
                # middle frame: first frames can be black/fade transitions
                seq_sig[key] = image_signature(
                    seq["frames"][len(seq["frames"]) // 2])
            return seq_sig[key]

        def score(seq, i):
            a, b = sig(seq), still_sig[i]
            if a is None or b is None:
                return None
            return float((a * b).sum())

        for i in list(attached):
            c = score(attached[i], i)
            if c is None or c < MATCH_MIN:
                orphans.append(attached.pop(i))
        candidates = []
        for seq in orphans:
            for i in range(len(stills)):
                if i in attached:
                    continue
                c = score(seq, i)
                if c is not None and c >= MATCH_MIN:
                    candidates.append((c, field_key(seq), seq, i))
        candidates.sort(key=lambda t: -t[0])
        used = set()
        for _c, key, seq, i in candidates:
            if key in used or i in attached:
                continue
            attached[i] = seq
            used.add(key)
        orphans = [s for s in orphans if field_key(s) not in used]
    views = [(still, attached.get(i)) for i, still in enumerate(stills)]
    views.extend((None, seq) for seq in orphans)
    return views


def view_field(view):
    """Active background of a view: its animation if it has one, else the still."""
    still, seq = view
    return seq or still


def build_cut_plan(cuts, views, offset=0):
    """(camera_index, entry_offset, pos, target, duration, [fields]) per cut.

    ROOM000/B/C are the decoded 15-view / 14-cut layout: cut 0 scrolls
    vertically between views 0 and 1 (stairs -> mud) and cut i owns view i+1.
    Other rooms pair cut i with view i (+ field offset); extra views stay
    unpaired and the panel sets them.
    """
    if not cuts:
        return []
    if (len(cuts) == 14 and len(views) == 15
            and all(still is not None for still, _seq in views)):
        plan = []
        for i, cut in enumerate(cuts):
            views_i = (views[0], views[1]) if i == 0 else (views[i + 1],)
            pair = [view_field(v) for v in views_i]
            pair = [f for f in pair if f is not None]
            plan.append((i, cut[0], cut[1], cut[2], cut[3], pair))
        return plan
    if views and all(still is None and seq and seq.get("band") for still, seq in views):
        # Band-strip rooms (Phantom Realm, ROOM409): stretch the full-width
        # strips over the frame.  The tallest band (arena floor view, e.g.
        # 512x160) goes to the highest camera, the next band (512x144 chamber)
        # to the other cameras; lower strips are overlays left unassigned.
        # Narrow strips (512x80, e.g. ROOM409's bridge band) are left for the
        # panel's Set Cut Background instead of stretching them full-screen.
        bands = [seq for _still, seq in views]
        tall = [b for b in bands if b.get("band", 0) >= 128]
        order = sorted(range(len(cuts)), key=lambda k: -cuts[k][1][1])
        if not tall:
            # Only narrow strips (ROOM409): the foreground water/steps band
            # belongs to the high overview camera; other cuts stay blank.
            chosen = {k: (bands[0] if rank == 0 else None)
                      for rank, k in enumerate(order)}
        elif len(tall) == 1:
            chosen = {k: tall[0] for k in range(len(cuts))}
        else:
            chosen = {k: (tall[0] if rank == 0 else tall[1])
                      for rank, k in enumerate(order)}
        return [(i, cut[0], cut[1], cut[2], cut[3],
                 [chosen[i]] if chosen[i] else [])
                for i, cut in enumerate(cuts)]
    plan = []
    for i, cut in enumerate(cuts):
        j = int(offset) + i
        field = view_field(views[j]) if 0 <= j < len(views) else None
        plan.append((i, cut[0], cut[1], cut[2], cut[3],
                     [field] if field else []))
    return plan


def field_key(field):
    return (f"g{field['group']:02d}"
            + (f"_f{field['index']:02d}" if field.get("still") else ""))


def field_by_key(fields, key):
    for field in fields:
        if field_key(field) == key:
            return field
    return None


def fields_payload(fields):
    out = []
    for f in fields:
        entry = {"group": f["group"], "index": f["index"],
                 "still": bool(f.get("still")),
                 "frames": [str(p) for p in f["frames"]]}
        if f.get("band"):
            entry["band"] = f["band"]
        out.append(entry)
    return out


def fields_from_root(root):
    try:
        return json.loads(root.get("oni_fields_json", "[]")) if root else []
    except Exception:
        return []


def scene_pairing(scene):
    try:
        return json.loads(scene.get("oni2_pairing", "{}"))
    except Exception:
        return {}


def scene_pairing_save(scene, room, keys):
    data = scene_pairing(scene)
    data[room] = keys
    scene["oni2_pairing"] = json.dumps(data)


def scene_pairing_clear(scene, room):
    data = scene_pairing(scene)
    if room in data:
        del data[room]
        scene["oni2_pairing"] = json.dumps(data)


def room_root(cam):
    if cam is None or not cam.get("oni_room"):
        return None
    return bpy.data.collections.get(f"{ROOT_PREFIX} {cam['oni_room']}")


def make_camera(room, index, pos, target, fov_deg):
    p = game_to_blender(pos)
    t = game_to_blender(target)
    fwd = (t - p).normalized()
    up = Vector((0.0, 0.0, 1.0))
    right = fwd.cross(up)
    if right.length < 1e-6:
        right = Vector((1.0, 0.0, 0.0))
    right.normalize()
    up2 = right.cross(fwd).normalized()
    rot = Matrix((right, up2, -fwd)).transposed().to_4x4()

    cam_data = bpy.data.cameras.new(f"{room} Cut {index:02d}")
    cam_data.sensor_fit = "VERTICAL"
    cam_data.angle_y = math.radians(fov_deg)
    cam_data.clip_start = 0.1
    cam_data.clip_end = 500.0
    cam = bpy.data.objects.new(f"{room} Cut {index:02d}", cam_data)
    cam.matrix_world = Matrix.Translation(p) @ rot
    return cam


def attach_field(cam, room, field, shot_start, pack):
    frames = field["frames"]
    img = field_image(room, field, pack)
    for bg in list(cam.data.background_images):
        cam.data.background_images.remove(bg)
    bg = cam.data.background_images.new()
    bg.image = img
    bg.alpha = 1.0
    bg.display_depth = "BACK"
    bg.frame_method = "STRETCH"          # field fills the 4:3 cut frame
    bg.image_user.frame_duration = len(frames)
    bg.image_user.frame_start = shot_start + 1
    bg.image_user.frame_offset = -1
    bg.image_user.use_cyclic = len(frames) > 1
    bg.image_user.use_auto_refresh = True
    bg.show_background_image = False     # planes are the default view
    cam.data.show_background_images = False
    return img


def backdrop_height(cam):
    """World height of the cut camera's view at the backdrop distance."""
    return 2.0 * BACKDROP_DISTANCE * math.tan(cam.data.angle_y / 2.0)


def add_backdrop_plane(cam, room, field, shot_start, name, aspect, pack):
    frames = field["frames"]
    img = field_image(room, field, pack)
    mat = make_background_material(f"{room}_BG{name}", img,
                                   len(frames), shot_start)
    mesh = make_quad_mesh(f"{room}_BG{name}")
    mesh.materials.append(mat)
    plane = bpy.data.objects.new(f"{room} BG.{name}", mesh)
    plane.parent = cam
    plane.location = (0.0, 0.0, -BACKDROP_DISTANCE)
    height = backdrop_height(cam)
    band = field.get("band") or 0
    if band and band < 128:
        # Narrow strip (ROOM409 foreground water/steps): bottom-anchored band
        # across the frame at double vertical scale (about 36% of the frame).
        band_h = height * min(0.95, (2.0 * band) / 448.0)
        plane.scale = (height * aspect, band_h, 1.0)
        plane.location = (0.0, -height / 2.0 + band_h / 2.0, -BACKDROP_DISTANCE)
    else:
        plane.scale = (height * aspect, height, 1.0)
    plane.hide_select = True
    plane["oni_backdrop"] = True
    plane["oni_field_key"] = field_key(field)
    return plane


def make_cut_backdrops(cam, room, plan_fields, shot_start, duration, index,
                       aspect, pack):
    """Renderable plates for one cut, visible only during its cut.

    Several fields stack as one tall panorama in camera space, centred on the
    camera axis (top plate above it, next plate below): the game's pan scrolls
    the window over this stack with a lens shift (setup_pan_camera), which
    carries the 3D layer along instead of moving the plates.
    """
    planes = []
    if not plan_fields:
        return planes
    height = backdrop_height(cam)
    start = shot_start + 1
    end = shot_start + max(1, int(round(duration))) + 1
    count = len(plan_fields)
    for n, field in enumerate(plan_fields):
        name = (f"{index:02d}" if count == 1
                else f"{index:02d}_{n + 1}")
        plane = add_backdrop_plane(cam, room, field, shot_start, name,
                                   aspect, pack)
        plane["oni_cut"] = index
        plane["oni_room"] = room
        if count > 1:
            plane.location.y = height * ((count - 1) / 2.0 - n)
        # hidden before the cut, visible for it, hidden at the next cut
        for frame, visible in ((max(0, start - 1), False), (start, True),
                               (end, False)):
            plane.hide_viewport = not visible
            plane.hide_render = not visible
            plane.keyframe_insert(data_path="hide_viewport", frame=frame)
            plane.keyframe_insert(data_path="hide_render", frame=frame)
        set_curve_interpolation(plane, ("hide_viewport", "hide_render"),
                                "CONSTANT")
        planes.append(plane)
    return planes


def setup_pan_camera(cam, shot_start, duration):
    """Opening pan: in game the 3D view is zoomed 2x and its lens shifts a
    full frame height across the cut, sliding window-style over the tall
    plate stack (camera mode 2: scale 2.0, +0x68 offset 112 -> -112)."""
    start = shot_start + 1
    end = shot_start + max(1, int(round(duration))) + 1
    for frame, shift in ((start, 0.5), (end, -0.5)):
        cam.data.shift_y = shift
        cam.data.keyframe_insert(data_path="shift_y", frame=frame)
    set_curve_interpolation(cam.data, ("shift_y",), "LINEAR")


def remove_plane(obj):
    mesh = obj.data
    mats = [m for m in mesh.materials if m] if mesh else []
    bpy.data.objects.remove(obj, do_unlink=True)
    if mesh is not None and mesh.users == 0:
        bpy.data.meshes.remove(mesh)
    for mat in mats:
        if mat.users == 0:
            bpy.data.materials.remove(mat)


def apply_cut_field(context, cam, root, field):
    """Reassign a cut's camera background and backdrop plane, and save it."""
    room = root["oni_room"]
    index = int(cam.get("oni_cut", 0))
    start = int(cam.get("oni_shot_start", 1))
    duration = int(round(cam.get("oni_duration", 1)))
    show_bg = cam.data.show_background_images

    attach_field(cam, room, field, start, False)
    cam.data.show_background_images = show_bg
    for bg in cam.data.background_images:
        bg.show_background_image = show_bg

    bg_coll = root.children.get(f"{room} Backgrounds")
    for obj in [o for o in bg_coll.objects
                if o.get("oni_cut") == index and o.get("oni_backdrop")]:
        remove_plane(obj)
    planes = make_cut_backdrops(cam, room, [field], start, duration, index,
                                640.0 / 480.0, False)
    for plane in planes:
        bg_coll.objects.link(plane)

    cam["oni_field_group"] = field["group"]
    cam["oni_field_index"] = field["index"]
    cam["oni_field_key"] = field_key(field)
    if "oni_pan_fields" in cam:
        del cam["oni_pan_fields"]
    if cam.get("oni_pan"):
        # reassigning a pan cut to one field: back to the cut's plain camera
        del cam["oni_pan"]
        cam.data.animation_data_clear()
        cam.data.shift_y = 0.0
        cam.data.angle_y = math.radians(float(cam.get("oni_fov_deg", 60.0)))
    root["oni_pairing_override"] = True

    cam_coll = root.children.get(f"{room} Cameras")
    cams = sorted((o for o in cam_coll.objects if o.type == "CAMERA"),
                  key=lambda o: o.name) if cam_coll else []
    scene_pairing_save(context.scene, room,
                       [c.get("oni_field_key", "") for c in cams])
    context.scene.frame_set(start + 1)     # show the edited cut immediately
    return planes[0] if planes else None


# ---------------------------------------------------------------------------
# Room picker: scan an Onimusha 2 game folder (DAT/ROOMxxx.DAT) by stage
# ---------------------------------------------------------------------------

_ROOMS = {}
_SCAN = {"source": "", "error": "", "stages": []}
# Last room code / stage the user actually selected (Blender stores operator
# enums as list indices, so they are tracked by code and restored on change).
_SEL = {"stage": "", "room": ""}


def _scan_source(source):
    source = str(source) if source else ""
    _ROOMS.clear()
    _SCAN.update({"source": source, "error": "", "stages": []})
    if not source:
        _SCAN["error"] = "set the Onimusha 2 game folder (with DAT/ROOMxxx.DAT)"
        return
    src = Path(source)
    if not src.is_dir():
        _SCAN["error"] = "set the Onimusha 2 game folder (not a file)"
        return
    cache = _load_camera_cache()
    dirty = [False]
    try:
        for p in sorted(src.rglob("*.dat")):
            stem = p.stem.upper()
            if not p.is_file() or not stem.startswith("ROOM"):
                continue
            if len(stem) not in (7, 8) or not stem[4:7].isdigit():
                continue
            if len(stem) == 8 and not ("A" <= stem[7] <= "J"):
                continue
            if (f"STAGE{stem[4]}", stem) in _ROOMS:
                continue
            # Skip data-only DATs (no cut-camera table, e.g. ROOM203A, ROOM205A..G)
            if not _dat_has_cameras_cached(p, cache, dirty):
                continue
            stage = f"STAGE{stem[4]}"
            _ROOMS[(stage, stem)] = {"stage": stage, "room": stem, "dat": str(p)}
    except OSError as exc:
        _SCAN["error"] = str(exc)
        return
    finally:
        if dirty[0]:
            _save_camera_cache(cache)
    if not _ROOMS:
        _SCAN["error"] = "no importable ROOMxxx.DAT files (with a camera table) found - point at the game folder with DAT"
        return
    _SCAN["stages"] = sorted({row["stage"] for row in _ROOMS.values()})


def _filtered_rooms(search, stage=None):
    terms = [t for t in (search or "").lower().split() if t]
    stages = _SCAN.get("stages") or []
    if not stage and stages:
        stage = stages[0]
    items = []
    for row in _ROOMS.values():
        if stage and row["stage"] != stage:
            continue
        hay = f"{row['room']} {row['stage']}".lower()
        if terms and not all(t in hay for t in terms):
            continue
        items.append((row["room"], row["room"], row["stage"]))
    items.sort(key=lambda it: it[0])
    return items


def _stage_items(self, context):
    stages = _SCAN.get("stages") or []
    return [(s, s, f"Stage {s}") for s in stages] or [("__none__", "(no stages)", "")]


def _room_items(self, context):
    items = _filtered_rooms(getattr(self, "search", ""), getattr(self, "stage", ""))
    return items or [("__none__", "(no room matches)", "")]


def _select_room(self):
    items = _filtered_rooms(getattr(self, "search", ""), getattr(self, "stage", ""))
    if not items:
        _SEL["room"] = ""
        try:
            self.room = "__none__"
        except Exception:
            pass
        return
    code = _SEL["room"]
    target = code if any(it[0] == code for it in items) else items[0][0]
    _SEL["room"] = target
    if getattr(self, "room", None) != target:
        try:
            self.room = target
        except Exception:
            pass


def _room_changed(self, context):
    value = getattr(self, "room", "")
    if value and value != "__none__":
        _SEL["room"] = value


def _search_changed(self, context):
    _select_room(self)


def _stage_changed(self, context):
    value = getattr(self, "stage", "")
    if value and value != "__none__":
        _SEL["stage"] = value
    _select_room(self)


def _pick_stage(self):
    stages = _SCAN.get("stages") or []
    if stages:
        target = _SEL["stage"] if _SEL["stage"] in stages else stages[0]
        _SEL["stage"] = target
    else:
        target = "__none__"
    if getattr(self, "stage", None) != target:
        try:
            self.stage = target
        except Exception:
            pass


def _source_changed(self, context):
    _scan_source(bpy.path.abspath(self.source) if self.source else "")
    _pick_stage(self)
    _select_room(self)


def _ensure_source(self):
    source = bpy.path.abspath(self.source) if self.source else ""
    if source != _SCAN["source"] or (not _ROOMS and not _SCAN["error"]):
        _source_changed(self, None)
    return source


class O2_OT_import_room(bpy.types.Operator):
    bl_idname = "import_scene.oni2_room"
    bl_label = "Import Onimusha 2 Room"
    bl_description = "Pick an Onimusha 2 room from the game folder (by stage, ROOMxxx.DAT)"
    bl_options = {"REGISTER", "UNDO"}

    source: StringProperty(
        name="Game Folder",
        subtype="DIR_PATH",
        description="Onimusha 2 game folder (with DAT/ROOMxxx.DAT) or the DAT folder",
        update=_source_changed,
    )
    stage: EnumProperty(name="Stage", items=_stage_items, description="Stage to list rooms from",
                        update=_stage_changed)
    search: StringProperty(
        name="Search",
        description="Filter the Room list by room name or stage (words are matched in any order)",
        options={"TEXTEDIT_UPDATE"},
        update=_search_changed,
    )
    room: EnumProperty(name="Room", items=_room_items, description="Room to import",
                       update=_room_changed)
    import_fields: BoolProperty(name="Import Field Board", default=True)
    pack_images: BoolProperty(name="Pack Images into .blend", default=False)
    show_3d_scene: BoolProperty(
        name="Show 3D Room Mesh",
        description="For real-time 3D rooms (ROOM409), show the cave set as a solid shaded mesh",
        default=True,
    )

    def invoke(self, context, event):
        addon = context.preferences.addons.get(__name__)
        if not self.source and addon and addon.preferences.source_path:
            self.source = addon.preferences.source_path
        _ensure_source(self)
        _pick_stage(self)
        _select_room(self)
        return context.window_manager.invoke_props_dialog(self, width=440)

    def draw(self, context):
        layout = self.layout
        layout.prop(self, "source", text="Game Folder")
        if _SCAN["error"]:
            layout.label(text=_SCAN["error"], icon="ERROR")
        elif not _ROOMS:
            layout.label(text="Set the Onimusha 2 game folder (with DAT/ROOMxxx.DAT)", icon="INFO")
        stages = _SCAN.get("stages") or []
        row = layout.row()
        row.enabled = len(stages) > 1
        row.prop(self, "stage", text="Stage")
        layout.prop(self, "search", text="Search", icon="VIEWZOOM")
        layout.prop(self, "room", text="Room")
        info = _ROOMS.get((getattr(self, "stage", ""), getattr(self, "room", "")))
        if info:
            layout.label(text=f"{info['room']}  -  {info['stage']}")
        else:
            layout.label(text="No room selected", icon="INFO")
        col = layout.column(align=True)
        col.prop(self, "import_fields")
        col.prop(self, "pack_images")
        col.prop(self, "show_3d_scene")

    def execute(self, context):
        _ensure_source(self)
        if _SCAN["error"]:
            self.report({"ERROR"}, _SCAN["error"])
            return {"CANCELLED"}
        row = _ROOMS.get((getattr(self, "stage", ""), getattr(self, "room", "")))
        if row is None:
            self.report({"ERROR"}, "No room selected")
            return {"CANCELLED"}
        addon = context.preferences.addons.get(__name__)
        if addon:
            addon.preferences.source_path = self.source
        ffmpeg = "ffmpeg"
        if addon and addon.preferences.ffmpeg:
            ffmpeg = addon.preferences.ffmpeg
        try:
            result = bpy.ops.import_scene.oni2_dat(
                "EXEC_DEFAULT",
                filepath=str(row["dat"]),
                import_fields=self.import_fields,
                pack_images=self.pack_images,
                show_3d_scene=self.show_3d_scene,
                ffmpeg=ffmpeg,
            )
        except RuntimeError as exc:
            self.report({"ERROR"}, f"{row['room']}: {exc}")
            return {"CANCELLED"}
        if "FINISHED" not in result:
            return {"CANCELLED"}
        return {"FINISHED"}


class O2_Preferences(bpy.types.AddonPreferences):
    bl_idname = __name__

    source_path: StringProperty(
        name="Game Folder",
        subtype="DIR_PATH",
        description="Onimusha 2 game folder (with DAT/ROOMxxx.DAT) used by the Import Room picker",
    )
    ffmpeg: StringProperty(
        name="FFmpeg",
        default="ffmpeg",
        description="FFmpeg with the IPU demuxer (in PATH by default)",
    )

    def draw(self, context):
        self.layout.prop(self, "source_path")
        self.layout.prop(self, "ffmpeg")


class O2_OT_import_dat(bpy.types.Operator, ImportHelper):
    bl_idname = "import_scene.oni2_dat"
    bl_label = "Import Onimusha 2 Room (.DAT)"
    bl_description = "Import cut cameras, IPU background fields and collision from ROOMxxx.DAT"
    bl_options = {"REGISTER", "UNDO"}

    filename_ext = ".DAT"
    filter_glob: StringProperty(default="*.DAT;*.dat", options={"HIDDEN"})
    fov_deg: FloatProperty(
        name="Fallback Vertical FOV", default=60.0, min=5.0, max=150.0,
        description="Used only if a camera record's FOV is outside 5..120 degrees; "
                    "otherwise the DAT camera FOV is used")
    field_offset: IntProperty(
        name="Field Offset", default=0, min=-64, max=64,
        description="Index offset for the fallback pairing when field and cut "
                    "counts differ; the panel editor fixes individual cuts")
    objects_folder: StringProperty(
        name="3D Folder (optional)", subtype="DIR_PATH",
        description="Folder with collision.obj / part*.obj (savestate export for now)")
    collision_only: BoolProperty(name="Collision Only", default=True)
    import_fields: BoolProperty(name="Import Field Board", default=True)
    pack_images: BoolProperty(name="Pack Images into .blend", default=False)
    show_3d_scene: BoolProperty(
        name="Show 3D Room Mesh",
        description="For real-time 3D rooms (ROOM409), show the cave set as a solid shaded mesh",
        default=True,
    )
    clear_startup: BoolProperty(
        name="Clear Startup Scene", default=True,
        description="Remove the default Cube/Light/Camera if this is an untouched scene")
    ffmpeg: StringProperty(
        name="FFmpeg", default="ffmpeg",
        description="FFmpeg with the IPU demuxer (in PATH by default)")

    def draw(self, context):
        layout = self.layout
        layout.prop(self, "fov_deg")
        layout.prop(self, "field_offset")
        layout.prop(self, "objects_folder")
        layout.prop(self, "collision_only")
        layout.prop(self, "import_fields")
        layout.prop(self, "pack_images")
        layout.prop(self, "clear_startup")
        layout.prop(self, "ffmpeg")
        layout.label(text="Backdrops are decoded from the DAT itself.", icon="INFO")

    def execute(self, context):
        dat_path = Path(bpy.path.abspath(self.filepath))
        try:
            data = dat_path.read_bytes()
        except Exception as exc:
            self.report({"ERROR"}, f"Cannot read DAT: {exc}")
            return {"CANCELLED"}

        clusters = dat_camera_entries(data)
        if not clusters:
            self.report({"ERROR"}, "No cut-camera table found in this DAT")
            return {"CANCELLED"}
        cuts = max(clusters, key=len)
        room = dat_path.stem.upper()

        fields, err = extract_fields(dat_path, data, self.ffmpeg)
        if err:
            if "No IPU" in err:
                self.report({"WARNING"}, err)
                fields = []
            else:
                self.report({"ERROR"}, err)
                return {"CANCELLED"}

        stills = [f for f in fields if f.get("still")]
        seqs = [f for f in fields if not f.get("still")]
        views = build_views(stills, seqs)
        plan = build_cut_plan(cuts, views, self.field_offset)

        packages = dat_collision_packages(data)
        scene = context.scene
        override = scene_pairing(scene).get(room)
        if override:
            if len(override) == len(plan):
                new_plan = []
                for p, key in zip(plan, override):
                    field = field_by_key(fields, key) if key else None
                    keep_pan = (p[5] and len(p[5]) > 1 and field is not None
                                and field_key(p[5][0]) == key)
                    new_plan.append(
                        p[:5] + (p[5] if keep_pan else ([field] if field else []),))
                plan = new_plan
            else:
                self.report({"WARNING"},
                            "Saved pairing does not match this cut plan; "
                            "using automatic pairing")
                override = None
        paired_count = sum(1 for p in plan if p[5])
        starts = {}
        frame = 0
        for index, entry in enumerate(plan):
            starts[index] = frame
            frame += max(1, int(round(entry[4])))
        total = max(1, frame)

        if self.clear_startup:
            clear_startup_scene()
        purge_room(scene, room)
        root = bpy.data.collections.new(f"{ROOT_PREFIX} {room}")
        root["oni_room"] = room
        root["oni_dat"] = str(dat_path)
        root["oni_fields"] = len(fields)
        root["oni_cuts"] = len(plan)
        root["oni_fields_json"] = json.dumps(fields_payload(fields))
        root["oni_paired"] = paired_count
        root["oni_pairing_override"] = bool(override)
        scene.collection.children.link(root)
        cam_coll = bpy.data.collections.new(f"{room} Cameras")
        bg_coll = bpy.data.collections.new(f"{room} Backgrounds")
        fields_coll = bpy.data.collections.new(f"{room} Fields")
        obj_coll = bpy.data.collections.new(f"{room} 3D")
        coll_coll = (bpy.data.collections.new(f"{room} Collision")
                     if packages else None)
        for child in (cam_coll, bg_coll, fields_coll, obj_coll, coll_coll):
            if child:
                root.children.link(child)
        fields_coll.hide_viewport = True
        fields_coll.hide_render = True      # reference board only
        if coll_coll:
            coll_coll.hide_viewport = True
            coll_coll.hide_render = True
            import_collision(room, packages, coll_coll)
            if self.show_3d_scene and is_3d_room(fields):
                add_3d_cave(room, packages, obj_coll)

        # cut cameras + one renderable backdrop per cut, markers in route order
        scene.timeline_markers.clear()      # the cut timeline is owned by this import
        aspect = 640.0 / 480.0
        cut_cameras = {}
        for i, (cam_index, entry_off, pos, target, fov, plan_fields) in enumerate(plan):
            start = starts[i]
            # record's last float = vertical FOV in degrees; also the preview slot
            # length in frames on the timeline
            fov_deg = fov if 5.0 <= fov <= 120.0 else self.fov_deg
            duration = fov
            pan = len(plan_fields) > 1
            # pan cut: the 3D view is zoomed 2x (tan(fov/2) halved) and lens-shifted
            cam_fov = (math.degrees(2.0 * math.atan(
                math.tan(math.radians(fov_deg) / 2.0) / 2.0))
                if pan else fov_deg)
            cam = make_camera(room, i, pos, target, cam_fov)
            cam["oni_room"] = room
            cam["oni_cut"] = i
            cam["oni_camera_index"] = cam_index
            cam["oni_dat_entry"] = entry_off
            cam["oni_duration"] = duration
            cam["oni_fov_deg"] = fov_deg
            cam["oni_pos_mm"] = pos
            cam["oni_target_mm"] = target
            cam["oni_shot_start"] = start
            if pan:
                cam["oni_pan"] = True
                setup_pan_camera(cam, start, duration)
            if plan_fields:
                field = plan_fields[0]
                attach_field(cam, room, field, start, self.pack_images)
                for plane in make_cut_backdrops(
                        cam, room, plan_fields, start, duration, i, aspect,
                        self.pack_images):
                    bg_coll.objects.link(plane)
                cam["oni_field_group"] = field["group"]
                cam["oni_field_index"] = field["index"]
                cam["oni_field_key"] = field_key(field)
                if len(plan_fields) > 1:
                    cam["oni_pan_fields"] = ",".join(
                        field_key(f) for f in plan_fields)
            cam_coll.objects.link(cam)
            cut_cameras[i] = cam
        for index in range(len(plan)):
            marker = scene.timeline_markers.new(
                f"{room} Cut {index:02d}", frame=starts[index] + 1)
            marker.camera = cut_cameras[index]

        # reference board of every decoded field
        if self.import_fields:
            x = z = 0.0
            per_row = 4
            for n, field in enumerate(fields):
                label = (f"Field g{field['group']:02d}"
                         + (f" f{field['index']:02d}" if field["still"] else ""))
                img = field_image(room, field, self.pack_images)
                plane = make_plane(
                    f"{room} {label}", img, (x, 0.0, z),
                    sequence=not field["still"], frames=len(field["frames"]),
                    pack=self.pack_images)
                plane.data.materials[0].name = (
                    f"{room}_board_g{field['group']:02d}_f{field['index']:02d}")
                plane["oni_group"] = field["group"]
                plane["oni_frame"] = field["index"]
                fields_coll.objects.link(plane)
                x += GAP_X
                if (n + 1) % per_row == 0:
                    x = 0.0
                    z -= GAP_Z

        # collision / parts
        if self.objects_folder:
            obj_dir = Path(bpy.path.abspath(self.objects_folder))
            if obj_dir.is_dir():
                count = import_objs(obj_dir, obj_coll, self.collision_only, room)
                self.report({"INFO"}, f"Imported {count} OBJ file(s)")

        scene.render.resolution_x, scene.render.resolution_y = 640, 480
        scene.render.resolution_percentage = 100
        scene.render.pixel_aspect_x = scene.render.pixel_aspect_y = 1.0
        scene.render.fps, scene.render.fps_base = 30, 1.0   # game runs at 30 fps
        scene.view_settings.view_transform = "Standard"     # keep the plates' sRGB colours
        scene.view_settings.look = "None"
        scene.frame_start = 1
        scene.frame_end = total
        scene.frame_set(1)
        if cut_cameras:
            scene.camera = cut_cameras[0]

        pans = [f"cut {i:02d}: {cam['oni_pan_fields']}"
                for i, cam in cut_cameras.items() if cam.get("oni_pan_fields")]
        msg = (f"{room}: {len(plan)} cuts, {len(fields)} fields, "
               f"{paired_count} paired, {total} frames")
        if packages:
            msg += ", collision " + "+".join(f"{len(p[2])}" for p in packages)
        if pans:
            msg += " (pan " + "; ".join(pans) + ")"
        if override:
            msg += " (saved override)"
        elif paired_count < len(plan):
            msg += "; set the rest in the panel"
        self.report({"INFO"}, msg)
        return {"FINISHED"}


def cut_field_items(self, context):
    cam = context.scene.camera
    root = room_root(cam)
    fields = fields_from_root(root) if root else []
    items = []
    for field in fields:
        key = field_key(field)
        if field.get("still"):
            label = f"still {field['index']:02d}"
        else:
            label = f"g{field['group']:02d} ({len(field['frames'])} frames)"
        items.append((key, label, key))
    return items or [("NONE", "(no fields)", "")]


class O2_OT_set_cut_field(bpy.types.Operator):
    bl_idname = "oni2.set_cut_field"
    bl_label = "Set Cut Background"
    bl_description = "Assign a decoded field to the active cut camera"
    bl_options = {"REGISTER", "UNDO"}

    field: EnumProperty(name="Field", items=cut_field_items)

    def invoke(self, context, event):
        cam = context.scene.camera
        root = room_root(cam)
        if root is None:
            self.report({"WARNING"}, "Select an imported cut camera first")
            return {"CANCELLED"}
        fields = fields_from_root(root)
        if not fields:
            self.report({"WARNING"}, "This room has no decoded fields")
            return {"CANCELLED"}
        keys = [field_key(f) for f in fields]
        current = cam.get("oni_field_key", "")
        self.field = current if current in keys else keys[0]
        return context.window_manager.invoke_props_dialog(self, width=420)

    def execute(self, context):
        cam = context.scene.camera
        root = room_root(cam)
        if root is None:
            self.report({"ERROR"}, "Select an imported cut camera first")
            return {"CANCELLED"}
        field = field_by_key(fields_from_root(root), self.field)
        if field is None:
            self.report({"ERROR"}, "Choose a field")
            return {"CANCELLED"}
        apply_cut_field(context, cam, root, field)
        self.report({"INFO"}, f"{cam.name}: {field_key(field)}")
        return {"FINISHED"}


class O2_OT_clear_pairing(bpy.types.Operator):
    bl_idname = "oni2.clear_pairing"
    bl_label = "Clear Pairing Override"
    bl_description = ("Forget this room's saved pairing; re-import to use the "
                      "automatic pairing again")
    bl_options = {"REGISTER", "UNDO"}

    def execute(self, context):
        cam = context.scene.camera
        root = room_root(cam)
        if root is None:
            self.report({"WARNING"}, "Select an imported cut camera first")
            return {"CANCELLED"}
        scene_pairing_clear(context.scene, root["oni_room"])
        root["oni_pairing_override"] = False
        self.report({"INFO"}, "Pairing override cleared; re-import the room")
        return {"FINISHED"}


class O2_OT_toggle_backgrounds(bpy.types.Operator):
    bl_idname = "oni2.toggle_backgrounds"
    bl_label = "Toggle Background Mode"
    bl_description = ("Switch between renderable backdrop planes and camera "
                      "background images")
    bl_options = {"REGISTER", "UNDO"}

    def execute(self, context):
        scene = context.scene
        cam = scene.camera
        room = cam.get("oni_room") if cam else None
        if not room:
            roots = [c for c in bpy.data.collections
                     if c.name.startswith(f"{ROOT_PREFIX} ")]
            room = roots[0].get("oni_room") if roots else None
        if not room:
            self.report({"WARNING"}, "No Onimusha 2 room in the scene")
            return {"CANCELLED"}
        bg_coll = bpy.data.collections.get(f"{room} Backgrounds")
        cams = [obj for obj in bpy.data.objects
                if obj.type == "CAMERA" and obj.get("oni_room") == room]
        if bg_coll is None or not cams:
            self.report({"WARNING"}, f"{room}: no backdrop planes; re-import the room")
            return {"CANCELLED"}

        planes_visible = not bg_coll.hide_viewport
        if planes_visible:
            shown = 0
            for obj in cams:
                if not obj.data.background_images:
                    continue
                for bg in obj.data.background_images:
                    bg.show_background_image = True
                obj.data.show_background_images = True
                shown += 1
            if not shown:
                self.report({"WARNING"}, f"{room}: no camera background images")
                return {"CANCELLED"}
            bg_coll.hide_viewport = True
            if context.screen:
                for area in context.screen.areas:
                    if area.type == "VIEW_3D":
                        region = area.spaces.active.region_3d
                        if region is not None:
                            region.view_perspective = "CAMERA"
            message = f"{room}: camera background images ({shown} cuts)"
        else:
            bg_coll.hide_viewport = False
            for obj in cams:
                obj.data.show_background_images = False
                for bg in obj.data.background_images:
                    bg.show_background_image = False
            message = f"{room}: backdrop planes"
        self.report({"INFO"}, message)
        if context.screen:
            for area in context.screen.areas:
                area.tag_redraw()
        return {"FINISHED"}


class O2_OT_goto_cut(bpy.types.Operator):
    bl_idname = "oni2.goto_cut"
    bl_label = "Go to Cut"
    bl_description = "Jump to the previous or next cut marker"
    bl_options = {"REGISTER", "UNDO"}

    direction: IntProperty(name="Direction", default=1)

    def execute(self, context):
        scene = context.scene
        markers = sorted((m for m in scene.timeline_markers if m.camera),
                         key=lambda m: m.frame)
        if not markers:
            self.report({"WARNING"}, "No cut markers in the scene")
            return {"CANCELLED"}
        if self.direction >= 0:
            target = next((m for m in markers if m.frame > scene.frame_current),
                          markers[-1])
        else:
            target = next((m for m in reversed(markers)
                           if m.frame < scene.frame_current), markers[0])
        scene.frame_set(target.frame)
        if target.camera:
            scene.camera = target.camera
        self.report({"INFO"}, f"{target.name} (frame {target.frame})")
        return {"FINISHED"}


class O2_OT_toggle_collection(bpy.types.Operator):
    bl_idname = "oni2.toggle_collection"
    bl_label = "Toggle Collection Visibility"
    bl_description = "Toggle this collection in the viewport or render"
    bl_options = {"REGISTER", "UNDO", "INTERNAL"}

    collection: StringProperty(name="Collection")
    mode: StringProperty(name="Mode", default="VIEW")

    def execute(self, context):
        coll = bpy.data.collections.get(self.collection)
        if coll is None:
            self.report({"WARNING"}, f"Collection not found: {self.collection}")
            return {"CANCELLED"}
        if self.mode == "RENDER":
            coll.hide_render = not coll.hide_render
        else:
            coll.hide_viewport = not coll.hide_viewport
        return {"FINISHED"}


class O2_OT_toggle_collision_wire(bpy.types.Operator):
    bl_idname = "oni2.toggle_collision_wire"
    bl_label = "Toggle Collision Wire"
    bl_description = "Switch the room's collision meshes between Textured and Wire display"
    bl_options = {"REGISTER", "UNDO", "INTERNAL"}

    room: StringProperty(name="Room")

    def execute(self, context):
        root = bpy.data.collections.get(f"{ROOT_PREFIX} {self.room}")
        coll = root.children.get(f"{self.room} Collision") if root else None
        if coll is None:
            self.report({"WARNING"}, "Collision collection not found")
            return {"CANCELLED"}
        wire = any(o.display_type != "WIRE" for o in coll.objects)
        for o in coll.objects:
            o.display_type = "WIRE" if wire else "TEXTURED"
        return {"FINISHED"}


class O2_PT_panel(bpy.types.Panel):
    bl_label = "Onimusha 2 Room Import"
    bl_space_type = "VIEW_3D"
    bl_region_type = "UI"
    bl_category = "Onimusha 2"

    def draw(self, context):
        layout = self.layout
        layout.operator("import_scene.oni2_room", text="Import Room...", icon="IMPORT")
        layout.operator("oni2.toggle_backgrounds", text="Toggle Background Mode",
                        icon="IMAGE_DATA")
        row = layout.row(align=True)
        row.operator("oni2.goto_cut", text="Previous Cut",
                     icon="TRIA_LEFT").direction = -1
        row.operator("oni2.goto_cut", text="Next Cut",
                     icon="TRIA_RIGHT").direction = 1
        cam = context.scene.camera
        if cam and cam.get("oni_room"):
            layout.label(text=f"{cam.name}  frame {context.scene.frame_current}")
            field_label = cam.get("oni_pan_fields") or cam.get("oni_field_key", "(none)")
            layout.label(text=f"Field: {field_label}")
            layout.operator("oni2.set_cut_field", text="Set Cut Background...",
                            icon="IMAGE_DATA")
            if scene_pairing(context.scene).get(cam["oni_room"]):
                layout.operator("oni2.clear_pairing",
                                text="Clear Pairing Override", icon="X")
        for root in [c for c in bpy.data.collections
                     if c.name.startswith(f"{ROOT_PREFIX} ")]:
            box = layout.box()
            room = root.get("oni_room", root.name)
            box.label(text=(f"{room}  ({root.get('oni_paired', 0)}/"
                            f"{root.get('oni_cuts', 0)} cuts, "
                            f"{root.get('oni_fields', 0)} fields)"),
                      icon="OUTLINER_COLLECTION")
            for child in root.children:
                row = box.row(align=True)
                row.label(text=child.name)
                view = row.operator(
                    "oni2.toggle_collection", text="", emboss=False,
                    icon="RESTRICT_VIEW_OFF" if not child.hide_viewport
                    else "RESTRICT_VIEW_ON")
                view.collection = child.name
                view.mode = "VIEW"
                render = row.operator(
                    "oni2.toggle_collection", text="", emboss=False,
                    icon="RESTRICT_RENDER_OFF" if not child.hide_render
                    else "RESTRICT_RENDER_ON")
                render.collection = child.name
                render.mode = "RENDER"
            coll = root.children.get(f"{room} Collision")
            if coll is not None:
                wire = all(o.display_type == "WIRE" for o in coll.objects)
                op = box.operator(
                    "oni2.toggle_collision_wire",
                    text=f"Collision Display: {'Wire' if wire else 'Textured'}",
                    icon="MOD_WIREFRAME" if wire else "MATERIAL")
                op.room = room
        addon = context.preferences.addons.get(__name__)
        if addon:
            prefs = addon.preferences
            box = layout.box()
            box.label(text="Source / FFmpeg")
            box.prop(prefs, "source_path")
            box.prop(prefs, "ffmpeg")


def menu_func(self, context):
    self.layout.operator(O2_OT_import_room.bl_idname,
                         text="Onimusha 2 Room...")


classes = (O2_OT_import_room, O2_OT_import_dat, O2_OT_set_cut_field,
           O2_OT_clear_pairing, O2_OT_toggle_backgrounds, O2_OT_goto_cut,
           O2_OT_toggle_collection, O2_OT_toggle_collision_wire,
           O2_Preferences, O2_PT_panel)


def register():
    for cls in classes:
        bpy.utils.register_class(cls)
    bpy.types.TOPBAR_MT_file_import.append(menu_func)


def unregister():
    bpy.types.TOPBAR_MT_file_import.remove(menu_func)
    for cls in reversed(classes):
        bpy.utils.unregister_class(cls)


if __name__ == "__main__":
    register()
