# Onimusha 2 Room Importer for Blender

Blender importer for Onimusha 2 cut cameras, renderable IPU backdrops, the cut timeline and room collision, read straight from the game's `ROOMxxx.DAT` files.

No game data is included: you need your own copy of Onimusha 2: Samurai's
Destiny (PS2) to use the importer.

Supported source: Onimusha 2 game folder — `DAT/ROOMxxx.DAT` (plus
`ROOMxxxA..J.DAT` variants), 466 rooms (retail); 474 rooms in the Jul 24, 2002
PAL prototype (`SLES_509.78`).

## Features

- **Import Room picker** (floating dialog): set the **Game Folder** (the game folder with `DAT/` or the `DAT` folder itself), pick a **Stage** (`STAGE0`..`STAGE9`, from the hundreds digit of `ROOMnnn`), optionally type in **Search** to filter the **Room** dropdown, then OK. The scan only lists DATs that actually contain a cut-camera table (235 importable rooms in retail; 243 in the prototype; data-only DATs such as `ROOM203A` / `ROOM205A..G` are skipped). The camera check is cached in `<temp>\oni2_import\camera_scan.json`: the first scan reads ~1.9 GB (~9 s), later scans take ~0.02 s.
- IPU fields are read from the raw `ipum` chunks and, for rooms that have none (e.g. STAGE2 `ROOM200`–`ROOM204`), from the compressed type-0x86 IPU frame pack (Huffman tree + token streams, decoded with a 16-bit prefix lookup table, ~10× faster than bit-by-bit and byte-identical) which holds their 512x448 stills / 512x224 fields. First import of such a room takes ~3 s (ROOM204), cached afterwards.
- Imports all cut cameras with per-cut FOV, pan cuts, the cut timeline (markers + frame durations), renderable IPU backdrop fields decoded from the DAT itself (FFmpeg with IPU support), the reference field board, and the room collision meshes (hidden by default).
- Panel: Toggle Background Mode, Previous/Next Cut, per-cut field assignment (Set Cut Background..., Clear Pairing Override), collection toggles, Collision Wire/Textured toggle, and preferences for the Game Folder and FFmpeg path.
- `File > Import > Onimusha 2 Room...` is the single menu entry for this add-on (the older single-file import operator is only kept internally for the picker).

## Installation

1. Open Blender.
2. `Edit > Preferences > Add-ons`.
3. Use `Install from Disk...` and select `oni2_import-0.9.6.zip` (from the Releases page).
4. Enable **Onimusha 2 Room**.

## Usage

- `File > Import > Onimusha 2 Room...`, or the **Onimusha 2** tab in the 3D View N-panel → **Import Room...**.
- Set the **Game Folder** (also saved as a preference), pick the **Stage**, filter with **Search** if wanted, pick the **Room** and OK.
- Scrub the timeline: each cut has its own camera and backdrop.

## Prototype Build (Jul 24, 2002 PAL)

The Hidden Palace prototype (`SLES_509.78`, `track.iso`) uses the same DAT formats and is supported by the same picker. Extract the ISO's `DAT\ROOM*.DAT` files (474 files, ~1.9 GB) into the prototype folder (e.g. a `DAT\` folder next to the ISO), then set **Game Folder** to the prototype folder or its `DAT` folder.

- 474 room files (retail has 466): 243 have camera tables and are listed (`STAGE0`: 30, `STAGE1`: 14, `STAGE2`: 29, `STAGE3`: 39, `STAGE4`: 21, `STAGE5`: 38, `STAGE6`: 15, `STAGE7`: 21, `STAGE8`: 25, `STAGE9`: 11). All 243 parse with collision + IPU backgrounds (no errors in a full sweep).
- 8 extra rooms that were removed from retail, all in `STAGE0`: `ROOM009C`, `ROOM009D`, `ROOM009E`, `ROOM009F` (15 cuts, 28 fields each) and `ROOM010A`, `ROOM010B`, `ROOM010C`, `ROOM010D` (14 cuts, 26 fields each). They are complete variant rooms (cutscene/state variants of `ROOM009` / `ROOM010`) and import fully, including collision and decoded backdrops.
- `ROOM409` is the same Fog Valley cave (9 cuts, same band fields, collision B = 713 vertices / 874 triangles, `ROOM409 Cave`).
- 309 of the 466 shared rooms have different byte sizes than retail (script/field changes); formats and the picker logic are unchanged. Backgrounds are identical to retail except the PAL localisation: one narration still each in `ROOM009`, `ROOM009B` and `ROOM010` carries English text instead of the retail Japanese.
- The prototype ELF is a debug build: it contains `< MAP DEBUG >`, `ROOM NO %d`, `ROOM%1d%1d%1d` (room file name pattern) and debug-tool paths (e.g. `ROOMJUMP.BIN`) that retail only ships as stubs in `DEBUG\`.

## Band Backdrops (Phantom Realm)

Four Phantom Realm rooms keep their backdrop as full-width partial-height strips instead of a 512x448 still; these are decoded at native height and stretched over the 4:3 frame like the game does:

- `ROOM805A`, `ROOM858`, `ROOM867`: 512x160 x 8 frames (arena floor, stretched full-screen on the highest camera, cut 1), 512x144 x 60 frames (chamber, on the other two cuts), plus a 512x80 x 60 mist strip kept in the Field Board (not auto-assigned).
- `ROOM820A`: 512x144 x 26 frames stretched on all 3 cuts.

`ROOM409` (Fog Valley cave: stairway, pool and ledges, a real-time 3D scene in game) has only 2D patches: the 512x80 x 60 stone-slab stair strip, a 208x48 water patch and a 64x48 steps patch. The slab strip is drawn as a bottom-anchored band across the lower ~36% of the frame (double vertical scale) on the high overview camera only (cut 1); the other cuts have no flat plate, and the two small patches remain selectable in the Field Board.
- **3D room mesh** (`Show 3D Room Mesh` option, on by default): for ROOM409 the cave set (the collision B package, 713 vertices / 874 triangles: jagged ledges, platforms, ramps) is shown as a solid normal-shaded purple-grey mesh `ROOM409 Cave` in the `ROOM409 3D` collection. The room's four 8-bit texture blocks (128x256, 80x256 with 256-colour palette, 256x256, 72x256) are present in the DAT but their pixel layout is not decoded yet (naive 8bpp/palette read looks scrambled, probably PS2-swizzled).

## Known Limits

- 234 of the 235 listed retail rooms get full-frame backgrounds (the 4 Phantom Realm rooms via stretched band strips); `ROOM409` gets only its 512x80 foreground slab band on cut 1 (the cave itself is a 3D scene in game). In the prototype all 243 listed rooms have backgrounds (242 full-frame + `ROOM409` bands).

## Preferences

- `Game Folder` – default source for the Import Room picker.
- `FFmpeg` – FFmpeg with the IPU demuxer (default `ffmpeg` from PATH).

## License

GPL-3.0 — see [LICENSE](LICENSE).

The DAT/IPU, camera, cut timeline and collision formats were reverse-engineered
from Onimusha 2: Samurai's Destiny (PS2, retail and the Jul 24, 2002 PAL
prototype). IPU backdrops are decoded with FFmpeg (IPU support), which is not
bundled.

Onimusha is a trademark of Capcom. This project is not affiliated with or
endorsed by Capcom and ships no game data.
