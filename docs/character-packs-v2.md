# Character Packs v2: layered avatar

Character Packs are local, offline artwork. Put a folder with a lowercase
slug and a UTF-8 `pack.json` in `.ai-workspace/face/packs/` (or the local
directory selected by `--packs-dir`). In a source checkout (including an
editable install), the default is relative to the IA Personal project root,
not the directory from which you launch the CLI. For a standalone wheel
installation without a checkout, it is relative to the current directory.
An explicit `--packs-dir` always uses the supplied directory (relative to
the launch directory if not absolute); a missing or invalid directory does
not silently fall back to another location. All three commands use the same
registry: `face-packs validate`, `face-simulate` and `chat-ui`.
The original v1.0 flat sprite and
speaking-sprite schema remains supported. Select the pack and performance
profile in Apariencia in chat-ui or the style panel in face-simulate.

## Manifest example

```json
{
  "schema_version": "2.0",
  "name": "Signature",
  "layers": {
    "base": "base.svg",
    "sclera": "sclera.png",
    "iris_left": "iris-left.png",
    "iris_right": "iris-right.png",
    "eyelids": "eyelids.svg",
    "brows": "brows.svg",
    "highlights": "highlights.png",
    "effects": "effects.svg",
    "status_indicator": "status.svg",
    "mouth": "rest-mouth.png",
    "speaking_mouth": "mouth.png",
    "lite_sprite": "lite.png"
  },
  "emotion_overrides": {
    "happy": {"layers": {"mouth": "happy-mouth.svg"}, "lite_sprite": "happy-lite.png"},
    "wink": {"layers": {"eyelids": "wink.svg"}},
    "sleepy": {"brows": "sleepy-brows.svg"},
    "alert": {"layers": {"status_indicator": "alert.svg"}}
  },
  "motion": {
    "max_iris_shift_px": 8,
    "max_brow_shift_px": 6,
    "max_brow_tilt_deg": 10
  }
}
```

Every referenced filename must exist. At least one of base or sclera is
required. All other layers are optional. Choose either iris (both eyes on
one image) or iris_left / iris_right. Choose either eyelids or eyelid_upper /
eyelid_lower. Overrides use the existing 15 emotions and can replace individual
layers or use a single full sprite. An omitted emotion uses the base layers.
When a split eyelid group replaces the combined group, supply both pieces if
needed. A per-eye iris override can use the shared iris for the other eye.
Overrides can also declare a top-level `lite_sprite` by itself or alongside
`layers` or a full `sprite`. The legacy flat layer-map form remains supported.
In lite mode a loaded emotional lite sprite takes precedence over the base
lite sprite; without either, essential layers are drawn instead of a full
emotion sprite.

Use transparent, aligned 240 × 240 PNG or SVG artboards. Keep eye artwork
within its own half of the canvas (x=0–119, x=120–239) centered near y=120;
brows rotate around (60,78) and (180,78), and the mouth around (120,192).
The sclera alpha acts as the iris mask, or the base alpha when sclera is
absent. Do not bake an opaque background into these layers: the mask and
lite background depend on transparency. The base should contain the ocular
silhouette; eyebrows, highlights and decorations belong on separate layers.
Full sprites and lite sprites are static illustration alternatives rather
than independently movable layers.
Use layer overrides to preserve moving irises, blinking and PAD-driven brows.
Bake neither `mouth` nor `status_indicator` into flat or lite sprites if
separate layers are declared. The renderer draws `mouth` at rest or, when
speaking and a `speaking_mouth` is declared, replaces it with the speaking
layer. If no speaking layer is declared, the resting mouth remains visible.
With a WAV timeline, the canvas scales the speaking layer from its visible
height and returns to the resting layer during pauses. A missing, transparent,
or dot-sized speaking layer uses a procedural mouth. Hide both separate
layers with the mouth visibility control.
`status_indicator` is a lightweight semantic overlay available in every
profile, including with flat and lite sprites. Declare it in an emotion
override (e.g. alert) for an emotion-dependent signal; a base indicator
is always drawn. `effects` remains decorative and desktop-only.

Motion defaults are 8 px iris movement (maximum 14), 6 px brow movement
(maximum 12), 10 degrees brow rotation (maximum 18); all values may be zero.
The renderer interpolates PAD and crossfades ready emotion overrides.
Layered eyes respond to listening, thinking and error states, as well as
surprise and curiosity. The iris shift remains within the configured radial
limit and each brow's translation and rotation are bounded independently.
Surprise scales the iris artwork (including a pupil baked into it); curiosity
adds asymmetry.
An unavailable optional image is skipped; a missing base image falls back to
the procedural renderer. Missing declared files at manifest validation make
the pack unavailable. Refresh packs after modifying the files.

## Performance profiles

- desktop: up to 60 FPS, all layers, idle pointer tracking and effects.
- embedded: up to 30 FPS, main layers, no heavy effects or procedural shadows,
  no pointer tracking. This is a visual/performance simulation of a 5 V /
  ESP32-S3 companion, **not a hardware certification or embedded firmware**.
- lite: up to 15 FPS, black canvas, no pointer/microsaccades, no halos or
  effects/highlights layers. Supply a high-contrast transparent lite_sprite
  for best results. Baked colors/effects on flat artwork cannot be removed
  independently.

The profile is independent of preset and the expression contract. Reduced
motion caps rendering at 15 FPS. Hidden tabs stop drawing. FPS limits are
browser cadence targets. Hardware timing and power consumption can differ.

## Validate local packs

Run from the workspace root (or choose a different local directory):

```powershell
python -m ai_workspace.cli face-packs validate
python -m ai_workspace.cli face-packs validate --packs-dir .ai-workspace/face/packs
```

This read-only, offline command checks both v1.0 and v2.0 pack directories,
including all declared assets, size limits, and SVG safety. It ignores loose
files. JSON output contains `valid`, `packs` (IDs, schema, render mode and
layer/override/sprite counts), `issues` (a blocking diagnostic per invalid
candidate with a code and, when available, the validated relative filename),
and non-blocking `warnings` for flat emotion sprites, missing lite/resting
mouth sprites and duplicate mouth assets. Invalid directory names are not
echoed. No absolute paths or raw exceptions are reported. Exit code 0 means
valid (warnings allowed); 2 means validation failed, including a missing or
unreadable root. PNG file existence, extension and size are checked rather
than decoding entire images. The command never edits or repairs a pack.

Only listed relative PNG/SVG assets within the pack are served. The manifest
is limited to 16 KiB, each asset to 512 KiB, and all distinct referenced assets
plus the manifest to 16 MiB. SVG illustrations must be static and self-contained
(local fragment references are allowed); active or external-resource SVGs are
rejected on serving. HTTP assets use same-origin protections and no-store.

## Avatar Studio (D4)

Both local interfaces use the shared appearance controls. Select a pack in the
thumbnail gallery or accessible select; the gallery uses only validated local
sprite URLs. GET /api/style adds `packs_diagnostics` (directory status, valid
and invalid counts, fixed codes without filesystem paths). Missing essential
layers degrade to procedural eyes; optional failures retain available layers.

`pack_tint_enabled` defaults to false, including legacy style payloads. Enable
it to recolor left/right irises and alert/error indicators without modifying
assets. A bounded per-pack cache preserves alpha and luminance. Size scales
the 240x240 composition around its center; spacing offsets eye halves within
10 px. Background is configurable except in lite; glow is desktop only.
Shared eyewear, headwear and blush overlay v2 layers. The mouth switch hides
the resting mouth; a declared speaking mouth remains independent. Precomposed
flat overrides and lite sprites cannot independently edit baked features;
tint/spacing customization uses independent layers instead. Restore resets
shared geometry, tint, glow, background and accessories, not the pack itself.
The standalone simulator retains its own expression controls. In chat-ui,
the avatar follows the live expression state.


## Avatar Studio Pro (D4.1)

Both interfaces automatically load and save the same local state:
`.ai-workspace/face/avatar-studio-state.json`. It sits beside the packs
directory, anchored by the same project-root resolution. An explicit
`--packs-dir` uses its parent; `--avatar-state-dir` explicitly isolates the state
directory (use a temporary directory for testing). Startup CLI style options
serve as the fallback when no valid saved state exists. No state file is
written until a style change or profile import succeeds.

The state and portable JSON profile have schema version `"1.0"`:

- `active_style`: complete validated FaceStyleConfig, including `show_fps`.
- `pack_overrides`: map of pack IDs to validated customization fields.
  Geometry, colors, tint, accessories, blush, mouth and performance settings
  are saved independently; the monitor is a shared studio preference.

Changes are committed atomically on control change (sliders preview locally
while dragging). Pack selection restores its own overrides; an uncustomized
pack starts from neutral defaults. Restore writes neutral overrides for the
active pack. A corrupt or missing state falls back safely to the startup
style. Simultaneous independent processes use atomic last-writer-wins saves;
each new mutation reloads the latest saved state.

Export/import use `GET /api/style/profile/export` and
`POST /api/style/profile/import` (same-origin JSON POST, maximum 128 KiB).
The exported profile contains no system paths or assets. Invalid profiles,
unknown fields, duplicate keys and out-of-range values are rejected without
replacing state. Missing local packs are reported by ID; the active view
falls back to eyes, retaining available overrides for later selection.
The active style takes precedence over its own override entry on import.

Enable **Mostrar monitor FPS** to display observed smoothed drawing FPS,
effective target (60/30/15, capped at 15 with reduced motion), active
performance profile and current recolor LRU occupancy (maximum 24).
Metrics update at most twice per second, are suspended for hidden tabs and
do not run when disabled. They are browser measurements, not a hardware
benchmark or certification for ESP32-S3.

## Avatar Studio avanzado (D4.2)

The optional `named_profiles` map extends schema 1.0 without changing legacy
packs or D4.1 imports. Keys are pack IDs (or `__procedural__` for eyes), then
profile names, then validated style overrides. Names contain 1–40 letters,
digits, spaces, underscores or hyphens, without leading/trailing spaces.
There are at most 20 names per pack; the complete JSON is limited to 128 KiB.
The FPS monitor remains a global preference rather than part of a named style.

Expand **Perfiles guardados** to save/update the current style, apply or delete
a named profile. The same-origin POST endpoints
`/api/style/profile/save`, `/api/style/profile/apply` and
`/api/style/profile/delete` take `{"pack_id":"robot","name":"Mi perfil"}`.
The pack must still be active; use `__procedural__` in eyes mode.
Applying changes the active style and its remembered override; deleting does
not change the current style.

Import now starts with `POST /api/style/profile/preview`, using the same
validated JSON and 128 KiB limit as import. It returns the effective render
mode, active pack, counts of pack overrides and named profiles, present/missing
pack IDs and warnings (missing IDs). It never writes or changes active state.
Confirm to send the same file to the existing import endpoint, or cancel.
Missing packs are retained. Import revalidates the file and availability.

**Deshacer / Rehacer** stores up to 30 confirmed style snapshots in memory,
including pack and preset selections. Slider drags create only one snapshot
on commit; unchanged styles are not duplicated. Ctrl+Z and Ctrl+Y (or
Ctrl+Shift+Z) work while Avatar Studio is visible, outside editing controls.
Undo/redo persists the restored style via the existing style endpoint. It
does not undo named-profile CRUD or replace the entire imported library.
History is local to the current page and disappears on reload.

**Abrir Companion Dock** opens `/companion` in a separate window on either
server. The read-only dock uses the shared canvas renderer, local expression
polling (150 ms) and style polling (750 ms), suspended while hidden. The
discrete Estado toggle reveals the operational state and FPS monitor, if
enabled. Browser window size/position is subject to popup settings. Both
routes retain loopback-only access, CSP and no-store responses.

## WAV lip sync (D5.1)

The conversation bridge analyzes the PCM WAV bytes generated by Piper or V14.
The standard library's `wave` reader accepts mono or stereo integer
PCM at 8–96 kHz with 8-, 16-, 24- or 32-bit samples. The analysis is capped at
16 MiB and 120 seconds. Each 25 ms window contributes an RMS level. An
amplitude gate keeps silence and quiet noise at zero. Audible windows are
normalized against the utterance peak with a floor for quiet recordings, then
smoothed.

Chat UI downloads the WAV from its loopback server using a single-use
`GET /api/lip-sync/wav?playback_id=<id>`. The WAV stays in RAM, is removed
when fetched, and expires after 15 seconds if unused. Cancellation and a
new turn release the current playback. The browser schedules the decoded
audio and mouth track at the same `AudioContext` time. The canvas samples
the envelope using `audioCtx.currentTime - startTime`. If the browser blocks
playback or cannot decode the audio, the reply stays visible and the chat
displays a playback warning.

The browser reports the offset from audio start to the server so other views
can use the host's monotonic timeline. The standalone simulator and Companion
Dock read `GET /api/lip-sync` on their own loopback origin. The response is
`{"track": null}` when inactive. An active response contains a `track` object
with these fields.

| Field | Meaning |
| --- | --- |
| `playback_id` | Unique 32-character hexadecimal ID for the playback |
| `started_at` | Host monotonic start time estimated from the browser's audio offset or recorded at CLI playback dispatch |
| `elapsed_ms` | Playback age in milliseconds when the server read the track |
| `duration_ms` | WAV duration rounded up to whole milliseconds |
| `frame_ms` | Window length, currently 25 ms |
| `amplitudes` | One normalized value from 0 to 1 per window, including zero for silence |

After the first read, the canvas sends `?playback_id=<id>` to request timing
without retransmitting the current track's amplitudes. A new ID always returns
its full track. Each visible view polls about every 100 ms and advances its
own cursor with `performance.now()`. It drops its cached samples when hidden
and requests a fresh offset when visible again. Track data stays in RAM. A
standalone simulator receives updates from `chat-live` using bounded loopback
POSTs with same-origin validation. Playback completion, errors, cancellation
and a new turn retire the active track. The read endpoint also expires a track
as soon as its duration elapses.

Eyes mode uses either the procedural mouth or the five-bar indicator,
depending on **Boca**. Both follow the amplitude during playback. Version
2 packs scale the independent `speaking_mouth` layer. Version 1 packs switch
between the available speaking and resting sprites. All three use the same
timeline across desktop, embedded and lite. With reduced motion enabled,
the renderer samples that same timeline at up to 15 FPS.

In `face-simulate`, click **Probar sincronización de boca** beside
**Speaking**. The preview displays the mouth and the speaking state for
2.5 seconds of pulses and pauses. It then returns to the current expression
and mouth setting. The preview takes place without audio or voice synthesis.

In the CLI on Windows, the timeline starts at dispatch to synchronous
`winsound.PlaySound` (`SND_MEMORY`). Device startup, loopback refresh and the
canvas frame schedule can affect alignment. `winsound` supplies no playback
cursor or device-onset timestamp. The CLI uses the existing expression
animation when the supplied audio cannot produce a bounded envelope.

## Autonomous avatar behavior (D5.2)

Eyes mode and the movable layers of v2 packs use the same visual behavior.
Offsets follow the existing expression transition weights. The breathing
transform applies to the eye group and keeps its artboard within its original
bounds. Mouth opening continues to follow the D5.1 playback timeline and
ExpressionStateContract v1.0 stays read-only for the renderer.

| Operational state | Eye behavior |
| --- | --- |
| `idle` | Gentle vertical breathing at roughly four seconds per cycle. In desktop, occasional short glances return to center and can accompany idle pointer tracking in layered packs. |
| `thinking`, `generating`, `executing` | Ease into a small upward and sideways gaze, strongest in `thinking`. |
| `listening` | Centered gaze with slightly raised, more open eyes where the emotion allows it. |
| `speaking` | Ease back to a centered gaze while the mouth follows playback. |
| `completed` | Ease back to center and resume gentle breathing. |
| `error` | Centered gaze with the existing error cues. |
| `suspended`, `offline` | Autonomous gaze and blinks fade with the inactive pose. |

Blink intervals vary between events. Blinking fades as `sleepy`, `wink` or
intense `happy` closes the eyes, then waits a fresh interval before resuming.
Pack gaze stays inside the manifest's iris movement limit. Precomposed full
and lite sprites display their baked pose. Use independent eye layers for
breathing, blinking and gaze.

| Profile or preference | Autonomous motion |
| --- | --- |
| `desktop` | Breathing up to 1.4 px, idle microsaccades and blinks scheduled 2.8–5.5 seconds apart with occasional quick doubles. |
| `embedded` | Breathing up to 0.65 px, smaller reflective gaze, and single blinks scheduled 3.6–6.5 seconds apart. |
| `lite` | Small reflective offsets with essential eye layers or Eyes mode, single blinks scheduled 4.8–7.6 seconds apart and no breathing. |
| `prefers-reduced-motion: reduce` | Static eye poses follow state changes. Breathing, autonomous gaze, pointer tracking and blinks are disabled. Active lip sync still runs at the reduced frame rate. |
