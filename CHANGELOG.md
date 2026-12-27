# Changelog

All notable changes to this project will be documented here.

Version numbers are kept roughly in step with VR2Gather releases (VRTstatistics 1.4.6
goes with VR2Gather 1.4.6). Versions are derived from
git tags (see `FILEVERSION` / `OLDEST_COMPATIBLE_VERSION` in `datastore.py` for the
combined.json format version scheme).

## [unreleased]

- `publish_plots` and `VRTstatistics-plot --type` save in the format named by the file extension and reject missing, unknown or conflicting extensions (#48)
- socket.io and TCP reflector get per-tile reader and writer roles, like the other transports; logs from before VR2Gather 1.4.7 keep `.all`, with a warning (#52)
- Latency plots: `receive_ms` shown as "TCP transfer" in both latency plots, only for direct TCP, without warnings for other protocols (#58)
- Resources plots: units on the axes (CPU % of one core, memory in GB committed, bandwidth in Mbit/s), readable legends (#59)
- `DataStore.versions()` includes `render_pipeline` (BIRP/URP), "unknown" for older logs (#55)
- Latency plots of logs from VR2Gather 1.4.7 on: "oldest on screen" for the new `latency_max_ms` (display age), voice latency without "(mean)"; older logs keep their old labels, so re-plots match published figures (#54)
- Line plots readable when lines overlap: 1 s median lines with faint raw data, widest line underneath; "youngest on screen" for renderer latency in new logs; bandwidth per direction for bidirectional sessions (#61)
- Dropped frames: a strip under the latency plot with drops per second per stage, on by default for logs from VR2Gather 1.4.7 on; dropped panel also shows skipped frames (#53)
- Dash writers got tile numbers one too low (`pc.writer.-1`); re-ingest Dash runs (#62)
- `checks.report_frame_accounting()`: per direction and tile, the frames each point cloud stage handled and why frames were lost between stages, for checker scripts (#57)
- More checks for checker scripts: `check_drops`, `check_unaccounted` (frame accounting above a threshold), `check_unused`, `check_unity_logs`; `frame_accounting()` returns the funnel as data (#53, #57)
- New view `user-perceived-latency`: per direction the picture age (oldest and youngest on screen) against the synchronizer target, their difference, the spread and the rendered frame rate (#63)
- `user-perceived-latency`: the bottom pane is a frame budget: frames captured per second, split into rendered and lost, by where they were lost; `framerates` shows the synchronizer (one call per Unity frame) on its own page as the render rate (#63)

## [1.4.6] — 2026-11-25

- Generic analysis code from TrolleyExperiment is now part of VRTstatistics: views `voice-activity`, `gaze` and `end-to-end-temporal-quality`, `VRTstatistics.checks` for post-session checker scripts, `DataStore` helpers for roles, role labels and colours, scenes, referenced files, orchestrator time and app versions, and per-experiment analysis modules loaded with `--module` (#39, #41, #32, #35, cwi-dis/VR2Gather#373)
- `latency` annotation renamed `media_path` and `latencies` views `latency-contributions`, old names still work; an annotation can have several instances (#43, #34)
- `VRTstatistics-plot`: repeatable `--type`, `--save-dir`; registering a view or annotation under a name that's taken is an error unless `replace=True` (#39)
- Readme: running experiments with released VR2Gather players, first launch of a new player, what to check before every set of runs (#50)
- Various minor bugs fixed (#45)

## [1.4.1] — 2026-07-07

- `VRTstatistics-ingest` gains `--module MODULE` (previously only on `VRTstatistics-annotate`), so ingest-time annotation steps defined outside VRTstatistics can register themselves in one step: `VRTstatistics-ingest -a <name> --module <module>`
- `--module` (both `ingest` and `annotate`) now falls back to searching upward from the current directory for a matching `<module>.py`/`<module>/` package when a plain import fails — lets a per-experiment analysis module (e.g. `vrts_trolley.py`) live at an experiment repo's root and still be importable from a session subdirectory several levels below, with no packaging/install step
- New internal `scripts/_modimport.py` shared by `ingest.py` and `annotate.py`
- readme: document the emerging per-experiment `vrts_<experiment>.py` pattern (custom `View`s + `AnnotationStep`s + `--module`); flag `VRTstatistics-plot`'s `--import` as inconsistent with the other two and due for unification later

## [1.4.0] — 2026-06-14

- Plot refactor (closes #21): extract / render / publish three-step pipeline
    - Introduce `PlotStyle` dataclass: `figsize`, `ylim_top`, `plot_kwargs`, `label_kwargs`, `tick_kwargs`, `legend_kwargs`, `legend_row_major` — construct once, reuse across all plots in an experiment
    - All `render_*` functions now take `style: PlotStyle`; `plot_*` wrappers remain backward-compatible
    - View registry: `View` subclasses self-register via `__init_subclass__`; `register_extractor` / `register_renderer` wire in functions (both overridable at runtime)
    - `VRTstatistics-plot --type NAME` produces a standard plot; `--list-types` enumerates registered types; `--import MODULE` loads external View subclasses
    - `extract_latencies` gains `show_framedrops` / `show_tileswitches` flags (replaces `show_disruptions` on `render_latencies`)
    - Add voice latency to `plot_latencies`; fix x-axis auto-scaling; role names in description
- Parser: fail fast on malformed stats lines (locale-induced comma decimal separators, cwi-dis/VR2Gather#318)
- Add `examples/latency-tiled-voice`; update `examples/latency` config
- readme: document NTP sync tools and Windows decimal separator workaround
- Refactor annotator into `SessionNormalizer` + declarative `AnnotationEngine` (closes #25)
    - New `VRTstatistics-annotate` CLI for re-annotating existing combined.json files
    - Add `--list` to `VRTstatistics-annotate` to show available annotation steps
    - Fix `combine()` to handle 1..N roles instead of exactly 2 (closes #23)
    - Fix `TileCombiner` double-applying `previous_filter` in chain (closes #19)
- Fix component_map collision when same component name appears on multiple machines
- Add `fileversion` to combined.json for schema compatibility checks
- Derive package versions from git tags via setuptools-scm
- Add `--version` to all CLI entry points

## [1.3.0] — last release before automated versioning

This is the last release that predates setuptools-scm version derivation. No
CHANGELOG was maintained before this point.
