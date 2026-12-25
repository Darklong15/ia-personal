# Character Packs v2: layered avatar

Character Packs are local, offline artwork. Put a folder with a lowercase
slug and a UTF-8 `pack.json` in `.ai-workspace/face/packs/` (or the local
directory selected by `--packs-dir`). The original v1.0 flat sprite and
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
    "speaking_mouth": "mouth.png",
    "lite_sprite": "lite.png"
  },
  "emotion_overrides": {
    "happy": {"sprite": "happy.png"},
    "wink": {"layers": {"eyelids": "wink.svg"}},
    "sleepy": {"brows": "sleepy-brows.svg"}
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

Use transparent, aligned 240 × 240 PNG or SVG artboards. Keep eye artwork
within its own half of the canvas (x=0–119, x=120–239) centered near y=120;
brows rotate around (60,78) and (180,78), and the mouth around (120,192).
The sclera alpha acts as the iris mask, or the base alpha when sclera is
absent. Do not bake an opaque background into these layers: the mask and
lite background depend on transparency. The base should contain the ocular
silhouette; eyebrows, highlights and decorations belong on separate layers.
Full sprites and lite sprites are static illustration alternatives rather
than independently movable layers.

Motion defaults are 8 px iris movement (maximum 14), 6 px brow movement
(maximum 12), 10 degrees brow rotation (maximum 18); all values may be zero.
The renderer interpolates PAD and crossfades ready emotion overrides.
An unavailable optional image is skipped; a missing base image falls back to
the procedural renderer. Missing declared files at manifest validation make
the pack unavailable. Refresh packs after modifying the files.

## Performance profiles

- desktop: up to 60 FPS, all layers, pointer tracking, subtle gaze, breathing,
  asymmetric blink and effects.
- embedded: up to 30 FPS, main layers, no heavy effects or procedural shadows,
  no pointer tracking. This is a visual/performance simulation of a 5 V /
  ESP32-S3 companion, **not a hardware certification or embedded firmware**.
- lite: up to 15 FPS, black canvas, no pointer/microsaccades, no halos or
  effects/highlights layers. Supply a high-contrast transparent lite_sprite
  for best results. Baked colors/effects on flat artwork cannot be removed
  independently.

The profile is independent of preset and the expression contract. Reduced
motion disables continuous incidental animation and caps rendering at 15 FPS;
hidden tabs stop drawing. FPS limits are browser cadence targets, not measured
hardware timing or power consumption.

Only listed relative PNG/SVG assets within the pack are served. The manifest
is limited to 16 KiB, each asset to 512 KiB, and all distinct referenced assets
plus the manifest to 16 MiB. SVG illustrations must be static and self-contained
(local fragment references are allowed); active or external-resource SVGs are
rejected on serving. HTTP assets use same-origin protections and no-store.
