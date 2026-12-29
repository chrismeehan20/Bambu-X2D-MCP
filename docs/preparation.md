# Compare settings and orientations in chat

Ask Claude or Codex to work on a named workspace project. Both printer modes support these tools. They need no printer access or control permission. Each comparison runs the installed Bambu Studio command line on private copies. It leaves the project, undo history and current slice alone.

> Analyze plate 1 of Bracket. Check thin walls, bed contact, overhangs and nozzle reach. Compare the current supports against normal and tree supports. Show the two best options with time, material, support removal concerns and any Studio warnings. Wait before editing.

> Compare the six orientations of the clip on plate 2 of Housing with tree supports. Minimize support material. Explain where the layer lines would fall relative to the load I described.

## Geometry check

`analyze_printability(project, plate=1)` returns dimensions in millimetres, a projected flat contact area, steep underside area, possible bounding-box overlaps and the reach of each nozzle for the object's base filament. Automatic nozzle assignments remain undecided until Studio slices the plate.

- Contact counts downward faces within 0.02 mm of the plate. Tall objects with small footprints warrant a first-layer check.
- Steep undersides slope more than 45° from vertical toward the bed. The estimate can include bridges that print without support.
- Closed, consistently wound parts receive up to 32 area-weighted wall samples and 32 clearance samples per mesh. Short rays test for opposing walls closer than two nozzle diameters and undersides with less than 6 mm of clearance below. A small gap or a thin wall near overhangs can make removal difficult.
- Open edges, nonmanifold edges, conflicting winding and degenerate triangles are reported. Parts with those issues skip thickness and clearance probes. Very dense ray intersections can also be skipped.
- Measurements use individual positive meshes. Samples can miss small features and enclosed supports. Intersecting components, negative volumes, object overrides, painting and actual extrusion width can all change the final toolpath. Review the slice preview.

## Compare settings

`compare_slices` compares the current project with normal and tree supports by default. To choose two to four distinct support modes, use `supports`. The following request gives priority to reducing measured support extrusion.

```json
{
  "project": "Bracket",
  "plate": 1,
  "supports": ["off", "normal", "tree"],
  "priority": "supports"
}
```

Alternatively, omit the top-level `supports` and give one to four `variants`. A baseline with the current settings is included automatically. Each variant starts from that baseline. The four supported settings appear below.

```json
{
  "project": "Bracket",
  "priority": "material",
  "variants": [
    {"layer_height": 0.16, "wall_loops": 3},
    {"sparse_infill_density": "15%", "supports": "tree"}
  ]
}
```

Use an integer wall count from 1 to 20, a whole infill percentage from 0% to 100%, and a numeric layer height from 0.02 to 0.8 mm suitable for the installed nozzle and preset. Studio can reject an incompatible combination. Support choices are `current`, `off`, `normal` and `tree`. The last two use automatic supports. Painted areas and object overrides remain in place.

## Compare orientations

`optimize_orientation` slices the original position and five rotations about the object's current centre. The other objects stay fixed. Each trial includes the full selected plate and the same chosen support mode. Give an object name or ID when several objects are printable on the plate.

```json
{
  "project": "Housing",
  "object": "clip",
  "plate": 2,
  "priority": "time",
  "supports": "normal"
}
```

The trials use ±90° around X and Y, plus 180° around X. They compare the six axis-aligned directions. Use `lay_flat` for slanted surfaces. Separate linked instances in Studio before rotating one of them. Rotations with overlapping object bounds are conservatively excluded. Inspect load direction, hidden surfaces and any height-specific pauses separately. The tools do not simulate strength.

## Read the result

- `ranked` contains successful trials, ordered with those requiring extra review last. `rejected` records failures and reasons. If every successful trial needs extra review, `suggested` is null.
- Studio estimates time and total grams. `support_extrusion_mm` sums positive filament extrusion on moving support and interface paths in the generated toolpath. Its unit is millimetres of feedstock. Purge, costs and physical ease of removal are separate considerations.
- Choose `time`, `material` or `supports` to minimize one metric. The default `balanced` score adds time and mass relative to the fastest and lightest trials. It adds up to 0.35 for support extrusion, 0.15 for reduced contact and 0.15 for overhang, each relative to the observed range from zero to maximum. Lower scores rank first. Balanced scoring breaks ties for the other priorities.
- Inspect `review` and `studio_warnings` before selecting an option. A suggestion is a comparison among the tested choices. It cannot establish that a part is safe to print.
- `edits` lists the exact `rotate_object` and `set_settings` calls for the selected option. Settings affect the project across all plates. Repeat the comparison if the project changed. After choosing in chat, apply the edits, run `render_preview`, then `slice` and `check_print`. Starting a print still requires a fresh review through `start_print`.

## Limits

Select a single plate starting at 1. Each analysis supports up to 64 printable objects, 128 components, 600,000 triangles and 750,000 vertices on the plate. Each Studio CLI trial has a two-minute timeout. The comparison stops launching new trials after twelve minutes. Allow extra time for mesh analysis and reading toolpaths. The project is locked during comparison. Independent edits outside the connector invalidate the result when detected.
