from __future__ import annotations
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Any, Callable, ClassVar, Dict, List, Optional, Tuple, Type
import numpy as np
import pandas as pd

from .datastore import DataStore, DataStoreError
from .annotation import engine
from .analyze import TileCombiner, SessionTimeFilter

__all__ = [
    "View",
    "LatencyView",
    "LatencyPerTileView",
    "ResourceView",
    "FramerateView",
    "PointcountView",
    "ProgressView",
    "extract_latencies",
    "extract_latencies_per_tile",
    "extract_resources",
    "extract_framerates",
    "extract_pointcounts",
    "extract_progress",
    "TCP_TRANSFER_LABEL",
    "has_new_latency_meanings",
    "has_drop_records",
    "PC_STAGES",
    "UserPerceivedLatencyView",
    "UPL_MEASURES",
    "FRAME_BUDGET_PARTS",
    "extract_user_perceived_latency",
]

# Legend name of the receive_ms layer in the latency plots (#58). Only direct TCP readers write
# receive_ms: the time from a packet's header until its body is complete. That is the transfer
# time, not the whole time on the network, and only noticeable for uncompressed point clouds.
TCP_TRANSFER_LABEL = "TCP transfer"


def has_new_latency_meanings(ds: DataStore, role: str) -> bool:
    """
    Whether the latency fields in the records of a receiving role have the meanings decided in
    cwi-dis/cwipc_unity#57 (#54):

    - point cloud `latency_max_ms`: highest display age (age of the point cloud on screen at every
      displayed frame). Before: highest arrival age, about one frame interval lower.
    - voice `latency_ms`: lowest over the stats interval. Before: the mean.
    - point cloud `latency_ms` (lowest arrival age) is the same in both, so it is the one to
      compare between old and new logs.

    Plots of old logs are deliberately left as they were, labels included, so that re-plotting a
    run gives the figure that was published from it. Only new logs get the new labels.

    New if the version record has `render_pipeline` (cwi-dis/VR2Gather#434, pushed together with
    both changes, so it also covers development builds that report the previous version), or if
    vr2gather is 1.4.7 or later (for combined.json files made before #55 stored render_pipeline).
    Not covered: a development build with a new VR2Gather but a cwipc_unity from before
    cwi-dis/cwipc_unity@b04e970.
    """
    versions = ds.versions(role)
    if versions["render_pipeline"] != "unknown":
        return True
    try:
        release = tuple(int(part) for part in versions["vr2gather"].split("+")[0].split("."))
    except ValueError:
        return False
    return release >= (1, 4, 7)


def has_drop_records(ds: DataStore) -> bool:
    """
    Whether a log has the drop reporting of cwi-dis/VR2Gather#457 (VR2Gather 1.4.7): one record
    per dropped frame (`drop=1, reason=…`), and the preparers' catch-up skips as `fps_skipped`
    instead of `fps_dropped` (#53).

    Recognised by `fps_skipped` in the point cloud preparer records, or by any drop record. Not
    by drop records alone: a new log without any drops has none.
    """
    for record in ds.data:
        if record.get("drop") == 1:
            return True
        if "fps_skipped" in record and str(record.get("component", "")).startswith("AsyncPointCloudPreparer"):
            return True
    return False


# Point cloud stages of a media path, in pipeline order: (side, role part, name shown) (#53).
PC_STAGES = [
    ("sender", "pc.grabber", "capturer"),
    ("sender", "pc.encoder", "encoder"),
    ("sender", "pc.writer", "transmitter"),
    ("receiver", "pc.reader", "receiver"),
    ("receiver", "pc.decoder", "decoder"),
    ("receiver", "pc.preparer", "preparer"),
    ("receiver", "pc.renderer", "renderer"),
]


def _pc_stage(component_role: str, sender: str, receiver: str) -> Optional[str]:
    """The PC_STAGES name of a component role on the media path from sender to receiver, or None."""
    for side, part, name in PC_STAGES:
        prefix = f"{sender if side == 'sender' else receiver}.{part}"
        if component_role == prefix or component_role.startswith(prefix + "."):
            return name
    return None


@dataclass
class View:
    """Base class for extracted plot data. Carries named DataFrames ready for rendering or CSV export."""
    _registry: ClassVar[Dict[str, Type[View]]] = {}
    _aliases: ClassVar[Dict[str, str]] = {"latencies": "latency-contributions", "latencies-per-tile": "latency-contributions-per-tile"}
    name: ClassVar[str] = ""
    default_filename: ClassVar[str] = ""
    required_annotation: ClassVar[Optional[str]] = None
    description: str
    # kw_only so that subclasses can declare fields without defaults.
    scenes: Optional[pd.DataFrame] = field(default=None, kw_only=True)

    def __init_subclass__(cls, replace: bool = False, **kwargs: Any) -> None:
        """Register a View type under its name. Taking over a name from another type needs replace=True."""
        super().__init_subclass__(**kwargs)
        if not cls.__dict__.get("name"):
            return
        existing = View._registry.get(cls.name)
        # The same class being defined again is a notebook cell being re-run or a module being reloaded.
        if existing and not replace and (existing.__module__, existing.__qualname__) != (cls.__module__, cls.__qualname__):
            raise DataStoreError(
                f"View name {cls.name!r} is already used by {existing.__module__}.{existing.__qualname__}. "
                f"To replace it in {cls.__module__}.{cls.__qualname__}, declare the class with replace=True."
            )
        View._registry[cls.name] = cls

    @classmethod
    def find(cls, name: str) -> Optional[Type[View]]:
        """Return the View type registered under `name` or an old name for it, or None."""
        return View._registry.get(View._aliases.get(name, name))

    @classmethod
    def register_extractor(cls, extractor: Callable) -> None:
        """Register a function as the extractor for this View type. Can be called again to override."""
        cls._extractor = extractor

    @classmethod
    def register_renderer(cls, renderer: Callable) -> None:
        """Register a function as the renderer for this View type. Can be called again to override."""
        cls._renderer = renderer

    @classmethod
    def extract(cls, ds: DataStore, **kwargs: Any) -> View:
        """Extract a View from a DataStore using the registered extractor."""
        extractor = getattr(cls, '_extractor', None)
        if extractor is None:
            raise NotImplementedError(f"No extractor registered for {cls.__name__}")
        return extractor(ds, **kwargs)

    def render(self, **kwargs: Any) -> list:
        """Render this View using the registered renderer."""
        renderer = getattr(type(self), '_renderer', None)
        if renderer is None:
            raise NotImplementedError(f"No renderer registered for {type(self).__name__}")
        return renderer(self, **kwargs)


@dataclass
class LatencyView(View):
    """Latency contributions: pipeline stage durations and end-to-end latency."""
    name: ClassVar[str] = "latency-contributions"
    default_filename: ClassVar[str] = "latency-contributions.pdf"
    required_annotation: ClassVar[str] = "media_path"
    area: pd.DataFrame
    end2end: pd.DataFrame
    framedrops: Optional[pd.DataFrame] = None  # Old logs: "PC Drop event" per record with fps_dropped > 0
    tileswitches: Optional[pd.DataFrame] = None
    # Columns of end2end with renderer latency_max_ms and latency_ms: their names depend on the
    # meanings in the log (#54, #61).
    max_latency_column: str = "max renderer latency"
    min_latency_column: str = "renderer latency"
    # New logs: one row per dropped frame of the media path: sessiontime, stage, reason (#53).
    drops: Optional[pd.DataFrame] = None


@dataclass
class LatencyPerTileView(View):
    """Per-tile latency breakdown for multi-tile sessions."""
    name: ClassVar[str] = "latency-contributions-per-tile"
    default_filename: ClassVar[str] = "latency-contributions-per-tile.pdf"
    required_annotation: ClassVar[str] = "media_path"
    per_tile: pd.DataFrame
    nTiles: int
    sender: str
    receiver: str


@dataclass
class ResourceView(View):
    """Resource usage: CPU, memory, and bandwidth per role."""
    name: ClassVar[str] = "resources"
    default_filename: ClassVar[str] = "resources.pdf"
    resources: pd.DataFrame
    # (sending role, receiving role) per direction, for bidirectional sessions only (#61).
    directions: List[Tuple[str, str]] = field(default_factory=list)


@dataclass
class FramerateView(View):
    """Frame rates and dropped frames per pipeline stage."""
    name: ClassVar[str] = "framerates"
    default_filename: ClassVar[str] = "framerates.pdf"
    required_annotation: ClassVar[str] = "media_path"
    fps: pd.DataFrame
    fps_dropped: pd.DataFrame


@dataclass
class PointcountView(View):
    """Receiver point counts over session time."""
    name: ClassVar[str] = "pointcounts"
    default_filename: ClassVar[str] = "pointcounts.pdf"
    required_annotation: ClassVar[str] = "media_path"
    pointcounts: pd.DataFrame


@dataclass
class ProgressView(View):
    """Point cloud pipeline progress: aggregate packet sequence numbers per stage."""
    name: ClassVar[str] = "progress"
    default_filename: ClassVar[str] = "progress.pdf"
    required_annotation: ClassVar[str] = "media_path"
    progress: pd.DataFrame


def extract_latencies(ds: DataStore, *, show_framedrops: Optional[bool] = None, show_tileswitches: bool = False) -> LatencyView:
    """
    Extract latency contribution data from a DataStore.

    show_framedrops: None (the default) shows dropped frames for logs with drop records (#53)
    and not for older logs, whose plots stay as they were. True also marks the old way for older
    logs: a "PC Drop event" for every record with fps_dropped > 0.
    """
    media_path = engine.ensure(ds, "media_path")
    sender = media_path["sender"]
    receiver = media_path["receiver"]

    area_filter = (
        TileCombiner(f"{sender}.pc.grabber.encoder_queue_ms", "encoder queue", "mean", combined=True) +
        TileCombiner(f"{sender}.pc.encoder.encoder_ms", "encoder", "mean", combined=True) +
        TileCombiner(f"{sender}.pc.encoder.transmitter_queue_ms", "transmitter queue", "mean", combined=True) +
        # Only direct TCP readers write receive_ms; see TCP_TRANSFER_LABEL (#58).
        TileCombiner(f"{receiver}.pc.reader.*.receive_ms", TCP_TRANSFER_LABEL, "max", combined=True, optional=True) +
        TileCombiner(f"{receiver}.pc.decoder.*.decoder_queue_ms", "decoder queues", "mean", combined=True) +
        TileCombiner(f"{receiver}.pc.decoder.*.decoder_ms", "decoders", "max", combined=True) +
        TileCombiner(f"{receiver}.pc.renderer.*.renderer_queue_ms", "renderer queues", "mean", combined=True)
    )
    area = ds.get_dataframe(
        predicate=f'"{sender}.pc.grabber" in component_role or "{sender}.pc.encoder" in component_role or "{receiver}.pc.reader" in component_role or "{receiver}.pc.decoder" in component_role or "{receiver}.pc.renderer" in component_role or component_role == "{receiver}.voice.renderer"',
        fields=[
            'sessiontime',
            'component_role.=encoder_queue_ms',
            'component_role.=encoder_ms',
            'component_role.=transmitter_queue_ms',
            'component_role.=receive_ms',
            'component_role.=decoder_queue_ms',
            'component_role.=decoder_ms',
            'component_role.=renderer_queue_ms',
        ]
    )
    area = area_filter(area)

    # Old logs keep their old labels, so a re-plot gives the published figure (#54, #61).
    if has_new_latency_meanings(ds, receiver):
        max_latency_column, min_latency_column = "oldest on screen", "youngest on screen"
    else:
        max_latency_column, min_latency_column = "max renderer latency", "renderer latency"
    end2end_filter = (
        TileCombiner(f"{receiver}.synchronizer.latency_ms", "synchronizer latency", "max", combined=True) +
        TileCombiner(f"{receiver}.pc.renderer.*.latency_ms", min_latency_column, "min", combined=True) +
        TileCombiner(f"{receiver}.pc.renderer.*.latency_max_ms", max_latency_column, "max", combined=True) +
        TileCombiner(f"{receiver}.voice.renderer.latency_ms", "voice latency", "mean", combined=True, optional=True)
    )
    end2end = ds.get_dataframe(
        predicate=f'"{receiver}.pc.renderer" in component_role or "{receiver}.synchronizer" in component_role or component_role == "{receiver}.voice.renderer"',
        fields=[
            'sessiontime',
            'component_role.=latency_ms',
            'component_role.=latency_max_ms',
        ]
    )
    end2end = end2end_filter(end2end)

    new_drops = has_drop_records(ds)
    if show_framedrops is None:
        show_framedrops = new_drops
    drops: Optional[pd.DataFrame] = None
    if show_framedrops and new_drops:
        rows = []
        for r in ds.data:
            if r.get("drop") == 1:
                stage = _pc_stage(str(r.get("component_role", "")), sender, receiver)
                if stage is not None:
                    rows.append({"sessiontime": r["sessiontime"], "stage": stage, "reason": r.get("reason", "unknown")})
        drops = pd.DataFrame(rows, columns=["sessiontime", "stage", "reason"])
    framedrops: Optional[pd.DataFrame] = None
    if show_framedrops and not new_drops:
        framedrops_df = ds.get_dataframe(fields=['component', 'sessiontime', 'fps_dropped'])
        framedrops_df = framedrops_df[framedrops_df['fps_dropped'] > 0].copy()
        if framedrops_df.shape[0] > 0:
            framedrops_df.loc[:, 'fps_dropped'] = 1
            framedrops_df.rename(columns={'fps_dropped': 'PC Drop event'}, inplace=True)
            framedrops = framedrops_df

    tileswitches: Optional[pd.DataFrame] = None
    if show_tileswitches:
        tileswitches_df = ds.get_dataframe(
            predicate='"component_role" in record and component_role == "receiver.pc.tileselector" and "tile0" in record',
            fields=['sessiontime', 'component']
        )
        if tileswitches_df.shape[0] > 0:
            tileswitches_df = tileswitches_df.assign(tile_switch=0)
            tileswitches_df.rename(columns={'tile_switch': 'Tile switch event'}, inplace=True)
            tileswitches = tileswitches_df

    return LatencyView(
        description=ds.describe(), scenes=ds.scenes(),
        area=area,
        end2end=end2end,
        framedrops=framedrops,
        tileswitches=tileswitches,
        max_latency_column=max_latency_column,
        min_latency_column=min_latency_column,
        drops=drops,
    )


def extract_latencies_per_tile(ds: DataStore) -> LatencyPerTileView:
    """Extract per-tile latency data from a DataStore. Requires nTiles > 1."""
    media_path = engine.ensure(ds, "media_path")
    sender = media_path["sender"]
    receiver = media_path["receiver"]
    nTiles = media_path.get("nTiles", 1)
    if nTiles <= 1:
        raise DataStoreError(f"per-tile latency contributions need more than one tile, this session has {nTiles}")
    per_tile = ds.get_dataframe(
        predicate=f'".pc." in component_role or component_role == "{receiver}.voice.renderer" or component_role == "{receiver}.synchronizer"',
        fields=[
            'sessiontime',
            'component_role.=downsample_ms',
            'component_role.=encoder_queue_ms',
            'component_role.=encoder_ms',
            'component_role.=transmitter_queue_ms',
            'component_role.=receive_ms',
            'component_role.=decoder_queue_ms',
            'component_role.=decoder_ms',
            'component_role.=renderer_queue_ms',
            'component_role.=latency_ms',
            'component_role.=latency_max_ms',
        ]
    )
    return LatencyPerTileView(
        description=ds.describe(), scenes=ds.scenes(),
        per_tile=per_tile,
        nTiles=nTiles,
        sender=sender,
        receiver=receiver,
    )


def extract_resources(ds: DataStore) -> ResourceView:
    """Extract resource usage data (CPU, memory, bandwidth) from a DataStore."""
    dataFilter = SessionTimeFilter()
    resources = ds.get_dataframe(
        predicate='component == "ResourceConsumption"',
        fields=['sessiontime', 'role.=cpu', 'role.=mem', 'role.=recv_bandwidth', 'role.=sent_bandwidth']
    )
    resources = dataFilter(resources)
    # Bidirectional: both roles show the other's point cloud (#61).
    roles = ds.roles()
    showing = {str(r.get("component_role", "")).split(".pc.renderer.")[0] for r in ds.data if ".pc.renderer." in str(r.get("component_role", ""))}
    directions: List[Tuple[str, str]] = []
    if len(roles) == 2 and set(roles) <= showing:
        directions = [(roles[0], roles[1]), (roles[1], roles[0])]
    return ResourceView(description=ds.describe(), scenes=ds.scenes(), resources=resources, directions=directions)


def extract_framerates(ds: DataStore) -> FramerateView:
    """Extract framerate data (fps and dropped frames per pipeline stage) from a DataStore."""
    media_path = engine.ensure(ds, "media_path")
    sender = media_path["sender"]
    receiver = media_path["receiver"]

    fps_filter = (
        TileCombiner(f"{sender}.voice.grabber.fps", "voice capturer", "min", combined=True, optional=True) +
        TileCombiner(f"{sender}.voice.encoder.fps", "voice encoder", "min", combined=True, optional=True) +
        TileCombiner(f"{sender}.voice.writer.fps", "voice transmitter", "min", combined=True, optional=True) +
        TileCombiner(f"{receiver}.voice.reader.fps", "voice receiver", "min", combined=True, optional=True) +
        TileCombiner(f"{receiver}.voice.preparer.fps", "voice preparer", "min", combined=True, optional=True) +
        TileCombiner(f"{sender}.pc.grabber.fps", "capturer", "min", combined=True) +
        TileCombiner(f"{sender}.pc.encoder.fps", "encoders", "min", combined=True) +
        TileCombiner(f"{sender}.pc.writer.*.fps", "transmitters", "min", combined=True) +
        TileCombiner(f"{receiver}.pc.reader.*.fps", "receivers", "min", combined=True) +
        TileCombiner(f"{receiver}.pc.decoder.*.fps", "decoders", "min", combined=True) +
        TileCombiner(f"{receiver}.synchronizer.fps", "synchronizer", "min", combined=True) +
        TileCombiner(f"{receiver}.pc.preparer.*.fps", "preparers", "min", combined=True) +
        TileCombiner(f"{receiver}.pc.renderer.*.fps", "renderers", "min", combined=True)
    )
    fps = ds.get_dataframe(
        predicate='component_role and "fps" in record',
        fields=['sessiontime', 'component_role.=fps']
    )
    fps = fps_filter(fps)

    new_drops = has_drop_records(ds)
    fps_dropped_filter = (
        TileCombiner(f"{sender}.voice.grabber.fps_dropped", "voice capturer dropped", "min", combined=True, optional=True) +
        TileCombiner(f"{sender}.voice.encoder.fps_dropped", "voice encoder dropped", "min", combined=True, optional=True) +
        TileCombiner(f"{receiver}.voice.reader.fps_dropped", "voice receiver dropped", "min", combined=True, optional=True) +
        TileCombiner(f"{receiver}.voice.preparer.fps_dropped", "voice preparer dropped", "min", combined=True, optional=True) +
        TileCombiner(f"{sender}.pc.grabber.fps_dropped", "capturer dropped", "sum", combined=True) +
        TileCombiner(f"{sender}.pc.encoder.fps_dropped", "encoders dropped", "sum", combined=True) +
        TileCombiner(f"{receiver}.pc.reader.*.fps_dropped", "receivers dropped", "sum", combined=True) +
        TileCombiner(f"{receiver}.pc.decoder.*.fps_dropped", "decoders dropped", "sum", combined=True) +
        # Before cwi-dis/VR2Gather#457 the preparers' fps_dropped were catch-up skips (#53).
        TileCombiner(f"{receiver}.pc.preparer.*.fps_dropped", "preparers dropped" if new_drops else "preparers dropped (skips)", "sum", combined=True) +
        TileCombiner(f"{receiver}.pc.preparer.*.fps_skipped", "preparers skipped", "sum", combined=True, optional=True) +
        TileCombiner(f"{receiver}.voice.preparer.fps_skipped", "voice preparer skipped", "sum", combined=True, optional=True)
    )
    fps_dropped = ds.get_dataframe(
        predicate='component_role and ("fps_dropped" in record or "fps_skipped" in record)',
        fields=['sessiontime', 'component_role.=fps_dropped', 'component_role.=fps_skipped']
    )
    fps_dropped = fps_dropped_filter(fps_dropped)

    return FramerateView(description=ds.describe(), scenes=ds.scenes(), fps=fps, fps_dropped=fps_dropped)


def extract_pointcounts(ds: DataStore) -> PointcountView:
    """Extract receiver point count data from a DataStore."""
    media_path = engine.ensure(ds, "media_path")
    receiver = media_path["receiver"]
    dataFilter = TileCombiner(f"{receiver}.pc.renderer.*.points_per_cloud", "points per cloud", "sum", combined=True, keep=True)
    pointcounts = ds.get_dataframe(
        predicate=f'"{receiver}.pc.renderer" in component_role',
        fields=['sessiontime', 'component_role.=points_per_cloud']
    )
    pointcounts = dataFilter(pointcounts)
    return PointcountView(description=ds.describe(), scenes=ds.scenes(), pointcounts=pointcounts)


def extract_progress(ds: DataStore) -> ProgressView:
    """Extract point cloud pipeline progress data from a DataStore."""
    media_path = engine.ensure(ds, "media_path")
    sender = media_path["sender"]
    nTiles = media_path.get("nTiles", 1)
    nQualities = media_path.get("nQualities", 1)

    df = ds.get_dataframe(
        predicate='"aggregate_packets" in record and component_role',
        fields=['sessiontime', 'component_role=aggregate_packets']
    )
    grabber_col = f'{sender}.pc.grabber'
    if grabber_col in df.columns:
        df = df.drop(columns=[grabber_col])
    if nTiles > 1:
        df = df.copy()
        for col in df.columns:
            if col == 'sessiontime':
                continue
            if '.all' in col:
                df[col] = df[col] / nTiles
            elif col == f"{sender}.pc.encoder":
                df[col] = df[col] / (nTiles * nQualities)

    return ProgressView(description=ds.describe(), scenes=ds.scenes(), progress=df)


@dataclass
class VoiceView(View):
    """Voice activity: per-role voice level over session time."""
    name: ClassVar[str] = "voice-activity"
    default_filename: ClassVar[str] = "voice-activity.pdf"
    voice_levels: pd.DataFrame  # sessiontime + one column per role (role.level)
    labels: Dict[str, str]
    role_colors: Dict[str, str]


def extract_voice(ds: DataStore, *, label_source: str = "role") -> VoiceView:
    """Extract voice levels from AsyncVoiceReader records. See DataStore.role_labels() for label_source."""
    voice_levels = ds.get_dataframe(
        predicate='component == "AsyncVoiceReader" and "level" in record',
        fields=['sessiontime', 'role.=level'],
    )
    return VoiceView(
        description=ds.describe(), scenes=ds.scenes(),
        voice_levels=voice_levels,
        labels=ds.role_labels(source=label_source),
        role_colors={role: ds.role_color(role) for role in ds.roles()},
    )


@dataclass
class GazeView(View):
    """Gaze timeline: which GazeTarget each role is looking at over session time."""
    name: ClassVar[str] = "gaze"
    default_filename: ClassVar[str] = "gaze.pdf"
    segments: pd.DataFrame  # role, target, t_start, t_end
    roles: List[str]
    labels: Dict[str, str]
    role_colors: Dict[str, str]


def extract_gaze(ds: DataStore, *, label_source: str = "role") -> GazeView:
    """Extract gaze segments from GazeTarget records. See DataStore.role_labels() for label_source."""
    try:
        gaze_records = ds.find_all_records('component == "GazeTarget"', "gaze events")
    except DataStoreError:
        gaze_records = []

    # Pair gazing=1 / gazing=0 events into segments.
    # Ignore initial gazing=0 emitted by GazeTarget.Start() (no open segment to close).
    open_segs: Dict[Any, float] = {}
    rows = []
    for r in sorted(gaze_records, key=lambda r: r['sessiontime']):
        key = (r['role'], r.get('target', ''))
        if r.get('gazing') == 1:
            open_segs[key] = r['sessiontime']
        elif r.get('gazing') == 0 and key in open_segs:
            rows.append({'role': key[0], 'target': key[1], 't_start': open_segs.pop(key), 't_end': r['sessiontime']})

    return GazeView(
        description=ds.describe(), scenes=ds.scenes(),
        segments=pd.DataFrame(rows, columns=['role', 'target', 't_start', 't_end']),
        roles=ds.roles(),
        labels=ds.role_labels(source=label_source),
        role_colors={role: ds.role_color(role) for role in ds.roles()},
    )


@dataclass
class EndToEndTemporalQualityView(View):
    """End-to-end temporal quality: how media reaches the user in time, per sender and receiver."""
    name: ClassVar[str] = "end-to-end-temporal-quality"
    default_filename: ClassVar[str] = "end-to-end-temporal-quality.pdf"
    latency: pd.DataFrame  # sessiontime, sender, receiver, medium, value, statistic
    continuity: pd.DataFrame  # sessiontime, sender, receiver, medium, value
    labels: Dict[str, str]
    role_colors: Dict[str, str]
    clock_desync: Optional[str]  # Goes into both directions' latency with opposite signs


# What each medium's latency was in old logs (before cwi-dis/cwipc_unity#57, see
# has_new_latency_meanings()): voice latency_ms a mean over the stats interval, point cloud
# latency_max_ms the highest arrival age, so the two weren't comparable and the plot said which
# was which. In new logs voice latency_ms is the lowest (when first heard) and point cloud
# latency_max_ms the oldest on screen, and the plot shows no statistic (#54).
LATENCY_STATISTICS = {"voice": "mean", "point cloud": "max"}
CONTINUITY_MEASURES = {"voice": "Voice dropped (%)", "point cloud": "Point cloud fps"}


def _worst_across_tiles(records: List[Dict[str, Any]], field_name: str, worst: str) -> pd.DataFrame:
    """Per time, the worst value of a field across tiles, using each tile's latest value."""
    per_tile = pd.DataFrame(records).pivot_table(index="sessiontime", columns="component_role", values=field_name, aggfunc="last")
    return getattr(per_tile.ffill(), worst)(axis=1).rename("value").reset_index()


def extract_end_to_end_temporal_quality(ds: DataStore, *, label_source: str = "role") -> EndToEndTemporalQualityView:
    """
    Extract what reaches the user, from the last stage of voice and point clouds.
    See DataStore.role_labels() for label_source.

    Only for two roles: voice records don't say whose voice they carry
    (cwi-dis/VR2Gather#381), so the sender is the other role. Point cloud latency
    is the highest and fps the lowest across tiles (#44).

    :raises DataStoreError: if there aren't exactly two roles, or neither medium has data.
    """
    roles = ds.roles()
    if len(roles) != 2:
        raise DataStoreError(f"end-to-end temporal quality requires exactly two roles, found {roles}")
    engine.ensure(ds, "component_role")
    latency = []
    continuity = []
    for sender, receiver in (roles, roles[::-1]):
        def add(table: List[pd.DataFrame], medium: str, values: pd.DataFrame) -> None:
            table.append(values.assign(sender=sender, receiver=receiver, medium=medium))

        # Old logs keep their old labels, so a re-plot gives the published figure (#54).
        new_meanings = has_new_latency_meanings(ds, receiver)

        def add_latency(medium: str, values: pd.DataFrame) -> None:
            statistic = "" if new_meanings else LATENCY_STATISTICS[medium]
            add(latency, medium, values.assign(statistic=statistic))

        records = [r for r in ds.data if r["role"] == receiver]
        voice = [
            r for r in records
            if str(r.get("component")).startswith("VoicePipelineOther") and "latency_ms" in r
        ]
        if voice:
            voice_table = pd.DataFrame(voice)[["sessiontime", "latency_ms", "zero_inserted_percentage"]]
            add_latency("voice", voice_table.rename(columns={"latency_ms": "value"})[["sessiontime", "value"]])
            add(continuity, "voice", voice_table.rename(columns={"zero_inserted_percentage": "value"})[["sessiontime", "value"]])
        point_clouds = [
            r for r in records
            if r["component_role"].startswith(f"{receiver}.pc.renderer.") and "latency_max_ms" in r
        ]
        if point_clouds:
            add_latency("point cloud", _worst_across_tiles(point_clouds, "latency_max_ms", "max"))
            add(continuity, "point cloud", _worst_across_tiles(point_clouds, "fps", "min"))
    if not latency:
        raise DataStoreError(f"{ds.filename}: no voice or point cloud records for end-to-end temporal quality")

    labels = ds.role_labels(source=label_source)
    desyncs = ds.session_metadata.get("desyncs", {})
    clock_desync = None
    # With a media path, describe() already shows it.
    if all(role in desyncs for role in roles) and not engine.instances(ds, "media_path"):
        uncertainties = ds.session_metadata.get("desync_uncertainties", {})
        uncertainty = max(uncertainties.get(role, 0) for role in roles) / 2
        difference = desyncs[roles[0]] - desyncs[roles[1]]
        clock_desync = f"clock desync {labels[roles[0]]} - {labels[roles[1]]}: {difference * 1000:.0f} ms ± {uncertainty * 1000:.0f}"
    return EndToEndTemporalQualityView(
        description=ds.describe(), scenes=ds.scenes(),
        latency=pd.concat(latency, ignore_index=True),
        continuity=pd.concat(continuity, ignore_index=True),
        labels=labels,
        role_colors={role: ds.role_color(role) for role in roles},
        clock_desync=clock_desync,
    )


# ── User-perceived latency (#63) ──────────────────────────────────────────────────────────────

@dataclass
class UserPerceivedLatencyView(View):
    """
    User-perceived point cloud latency, per direction (#63): how old the picture on screen is,
    against the synchronizer target. Terms (glossary of #63): oldest on screen (renderer
    latency_max_ms, the highest display age), youngest on screen (renderer latency_ms, the lowest
    arrival age), synchronizer target (synchronizer latency_ms).
    """
    name: ClassVar[str] = "user-perceived-latency"
    default_filename: ClassVar[str] = "user-perceived-latency.pdf"
    measures: pd.DataFrame  # sessiontime, sender, receiver, measure, value (one of UPL_MEASURES)
    directions: List[Tuple[str, str]] = field(default_factory=list)  # (sender, receiver), in pane order


# The measures of UserPerceivedLatencyView, in pane order: (measure, pane, unit).
UPL_MEASURES = [
    ("synchronizer target", "picture age", "ms"),
    ("oldest on screen", "picture age", "ms"),
    ("youngest on screen", "picture age", "ms"),
    ("oldest on screen − synchronizer target", "oldest − target", "ms"),
    ("spread", "spread", "ms"),                       # oldest − youngest on screen
    # The frame budget: per second, the frames captured, and how many of them were rendered and
    # where the others were lost; rendered + all losses = captured. See FRAME_BUDGET_PARTS.
    ("captured", "frame budget", "per second"),
]

# The parts of the frame budget, bottom to top in the plot: (measure, where, counter). A counter
# "drop:<stage>" counts the drop records of that PC_STAGES stage; "<role part>:<field>" sums an n_*
# counter of that stage. Same sources as checks.frame_accounting() (#57), but per second (#63).
FRAME_BUDGET_PARTS = [
    ("rendered", "receiver", "pc.renderer:n_pointclouds"),
    ("unused at the capturer", "sender", "pc.grabber:n_unused"),
    ("dropped at the capturer", "sender", "drop:capturer"),
    ("dropped at the encoder", "sender", "drop:encoder"),
    ("not sent (peer not ready, refused)", "sender", "pc.writer:n_unused,drop:transmitter"),
    ("lost in the network", "receiver", "pc.reader:n_incomplete,pc.reader:n_missing"),
    ("lost in the connector", "receiver", "pc.reader:n_skipped,pc.reader:n_late"),
    ("dropped at the receiver", "receiver", "drop:receiver"),
    ("dropped at the decoder", "receiver", "drop:decoder"),
    ("skipped or dropped at the preparer", "receiver", "pc.preparer:n_skipped,drop:preparer"),
    ("unaccounted", "", ""),  # captured − rendered − all the above
]

# Fewer periodic records per renderer than this means the log has only final stats records
# (StatisticsConfig.interval < 0, the VR2Gather default): no time series to plot.
_MIN_PERIODIC_RECORDS = 3


def _over_tiles(records: List[Dict[str, Any]], field_name: str, how: str) -> pd.Series:
    """Per time, the highest or lowest value of a field over the tiles, using each tile's latest value."""
    per_tile = pd.DataFrame(records).pivot_table(index="sessiontime", columns="component_role", values=field_name, aggfunc="last")
    return getattr(per_tile.ffill(), how)(axis=1)


# Seconds per bin of the frame budget, and how many bins its rolling mean spans (#63).
_BUDGET_BIN_S = 1.0
_BUDGET_SMOOTH_BINS = 3


def _frame_budget(ds: DataStore, sender: str, receiver: str) -> Dict[str, pd.Series]:
    """
    Per second (bins of _BUDGET_BIN_S, smoothed over _BUDGET_SMOOTH_BINS bins): the frames captured,
    and the FRAME_BUDGET_PARTS, so that rendered + all losses = captured (#63).

    Counts are assigned to the bin of the record that reports them. Tiles: the capturer is shared;
    for later stages the tile with the fewest frames rendered, and per loss the tile that lost
    the most, so the budget is for complete pictures (an approximation when tiles lose different
    frames). Unaccounted (frames that no counter explains) is captured − rendered − all losses, at
    least 0; frames on their way at a bin boundary make it uneven.
    """
    roles = {"sender": sender, "receiver": receiver}
    end = max((r["sessiontime"] for r in ds.data if "sessiontime" in r), default=0.0)
    bins = np.arange(0.0, end + _BUDGET_BIN_S, _BUDGET_BIN_S)
    if len(bins) < 2:
        return {}

    def per_second(times: List[float], counts: List[float]) -> pd.Series:
        hist, _ = np.histogram(times, bins=bins, weights=counts)
        return pd.Series(hist / _BUDGET_BIN_S, index=bins[:-1] + _BUDGET_BIN_S / 2)

    def counted(side: str, spec: str) -> pd.Series:
        """Frames per second for one "drop:<stage>" or "<role part>:<field>", the worst tile."""
        role = roles[side]
        per_tile: Dict[str, Tuple[List[float], List[float]]] = defaultdict(lambda: ([], []))
        if spec.startswith("drop:"):
            stage = spec.split(":", 1)[1]
            for r in ds.data:
                if r.get("drop") == 1 and "sessiontime" in r and _pc_stage(str(r.get("component_role", "")), sender, receiver) == stage:
                    tile = str(r.get("stream", r.get("component_role", "")))
                    per_tile[tile][0].append(r["sessiontime"]); per_tile[tile][1].append(1.0)
        else:
            part, field_name = spec.split(":", 1)
            prefix = f"{role}.{part}"
            for r in ds.data:
                cr = str(r.get("component_role", ""))
                if (cr == prefix or cr.startswith(prefix + ".")) and isinstance(r.get(field_name), (int, float)) and "sessiontime" in r:
                    per_tile[cr][0].append(r["sessiontime"]); per_tile[cr][1].append(float(r[field_name]))
        if not per_tile:
            return pd.Series(0.0, index=bins[:-1] + _BUDGET_BIN_S / 2)
        rates = pd.concat([per_second(t, c) for t, c in per_tile.values()], axis=1)
        return rates.min(axis=1) if spec == "pc.renderer:n_pointclouds" else rates.max(axis=1)

    captured = counted("sender", "pc.grabber:n_pointclouds")
    parts: Dict[str, pd.Series] = {}
    for measure, side, specs in FRAME_BUDGET_PARTS:
        if not side:
            continue
        parts[measure] = sum((counted(side, spec) for spec in specs.split(",")), pd.Series(0.0, index=captured.index))
    parts["unaccounted"] = (captured - sum(parts.values())).clip(lower=0)
    smooth = lambda v: v.rolling(_BUDGET_SMOOTH_BINS, center=True, min_periods=1).mean()
    result = {"captured": smooth(captured)}
    result.update({measure: smooth(values) for measure, values in parts.items()})
    return result


def extract_user_perceived_latency(ds: DataStore) -> UserPerceivedLatencyView:
    """
    Extract the user-perceived latency per direction (#63).

    - Tiles: youngest and oldest on screen are both the highest over the tiles (a complete
      picture is on screen only once its last tile has arrived). The frame budget: see _frame_budget().
      All tiles are assumed to be shown: tile selection is not handled (never used so far).
    - Oldest on screen − synchronizer target uses the target at the time of each renderer record.
    - Known limitation: when the sender leaves before the scene ends, its last point cloud stays
      on screen and oldest on screen keeps growing (cwi-dis/cwipc_unity#104).
    - Quality switches (multi-quality tiles) are not marked yet.

    :raises DataStoreError: for logs from before VR2Gather 1.4.7 (oldest on screen had another
        meaning, #54), logs with only final stats records, or when no direction has point clouds.
    """
    engine.ensure(ds, "component_role")
    roles = ds.roles()
    if not all(has_new_latency_meanings(ds, role) for role in roles):
        raise DataStoreError("user-perceived latency needs logs from VR2Gather 1.4.7 or later: before that, renderer latency_max_ms meant something else (#54)")
    candidates = [(roles[0], roles[1]), (roles[1], roles[0])] if len(roles) == 2 else []
    rows = []
    directions = []
    for sender, receiver in candidates:
        renderers = [r for r in ds.data if str(r.get("component_role", "")).startswith(f"{receiver}.pc.renderer.") and "latency_max_ms" in r]
        if not renderers:
            continue
        per_renderer = pd.Series([r["component_role"] for r in renderers]).value_counts()
        if per_renderer.max() < _MIN_PERIODIC_RECORDS:
            raise DataStoreError("user-perceived latency needs periodic stats records; this log has only final ones (set StatisticsConfig.interval >= 0)")
        target_records = [r for r in ds.data if r.get("component_role") == f"{receiver}.synchronizer" and "latency_ms" in r]
        if not target_records:
            raise DataStoreError(f"{sender} → {receiver}: point clouds but no synchronizer records")
        oldest = _over_tiles(renderers, "latency_max_ms", "max")
        youngest = _over_tiles([r for r in renderers if "latency_ms" in r], "latency_ms", "max")
        target = pd.Series({r["sessiontime"]: r["latency_ms"] for r in target_records}).sort_index()
        target_at_oldest = pd.Series(np.interp(oldest.index, target.index, target.values), index=oldest.index)
        series = {
            "synchronizer target": target,
            "oldest on screen": oldest,
            "youngest on screen": youngest,
            "oldest on screen − synchronizer target": oldest - target_at_oldest,
            "spread": oldest - youngest.reindex(oldest.index).ffill(),
        }
        series.update(_frame_budget(ds, sender, receiver))
        for measure, values in series.items():
            values = values.dropna()
            rows.append(pd.DataFrame({"sessiontime": values.index, "value": values.values}).assign(sender=sender, receiver=receiver, measure=measure))
        directions.append((sender, receiver))
    if not directions:
        raise DataStoreError(f"{ds.filename}: no point clouds in any direction")
    return UserPerceivedLatencyView(
        description=ds.describe(), scenes=ds.scenes(),
        measures=pd.concat(rows, ignore_index=True)[["sessiontime", "sender", "receiver", "measure", "value"]],
        directions=directions,
    )


# ── Register extractors ────────────────────────────────────────────────────────

LatencyView.register_extractor(extract_latencies)
LatencyPerTileView.register_extractor(extract_latencies_per_tile)
ResourceView.register_extractor(extract_resources)
FramerateView.register_extractor(extract_framerates)
PointcountView.register_extractor(extract_pointcounts)
ProgressView.register_extractor(extract_progress)
VoiceView.register_extractor(extract_voice)
GazeView.register_extractor(extract_gaze)
EndToEndTemporalQualityView.register_extractor(extract_end_to_end_temporal_quality)
UserPerceivedLatencyView.register_extractor(extract_user_perceived_latency)
