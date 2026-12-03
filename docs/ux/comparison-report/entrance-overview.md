# UX-2: Entrance Overview Component (`RG-3`)

## Scene Context States

```mermaid
flowchart LR
    B["Baseline & Final Frames"] --> C{"Visually differ?"}
    C -->|No / Single frame| S["Single clean scene preview (RG-3)"]
    C -->|Yes| D["Interactive Before/After comparison (Wipe Slider / Side-by-Side)"]
```

- `Entrance Overview` replaces `Whole-Path Overview` inside `RG-2` and summary tables.
- When `entrance_changed` is `false` (pixel-identical entrance frames, minor status-bar clock noise only, or only a single entrance snapshot attached), the report renders a single clean image frame wrapped in physical bounds with click-to-zoom lightbox support and no comparison toggle controls.
- When `entrance_changed` is `true` and both baseline and final frames are present, the report renders the interactive `Wipe Slider` and `Side-by-Side` comparison widget using detected difference annotations.
- When neither baseline nor final entrance snapshot is attached, the section is omitted rather than rendering an empty placeholder.
