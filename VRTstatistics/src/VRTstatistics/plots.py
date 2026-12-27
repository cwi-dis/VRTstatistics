import os
import warnings
from dataclasses import dataclass, field
from typing import Callable, Tuple, Optional, List, Dict, Any, cast, Literal
from matplotlib.axes import Axes
from matplotlib.backend_bases import FigureCanvasBase
from matplotlib.figure import Figure
import matplotlib.colors as mcolors
import matplotlib.patches as mpatches
import pandas as pd
import matplotlib.pyplot as pyplot
from matplotlib.backends.backend_pdf import PdfPages
from mpl_toolkits.axes_grid1 import make_axes_locatable
import numpy as np

from .datastore import DataStore, DataStoreError, Predicate
from .analyze import DataFrameFilter, TileCombiner, SessionTimeFilter
from .annotation import engine
from .views import (
    LatencyView, LatencyPerTileView, ResourceView, FramerateView, PointcountView, ProgressView, VoiceView, GazeView,
    EndToEndTemporalQualityView, CONTINUITY_MEASURES,
    extract_latencies, extract_latencies_per_tile, extract_resources,
    extract_framerates, extract_pointcounts, extract_progress,
    extract_voice, extract_gaze, TCP_TRANSFER_LABEL, PC_STAGES,
    UserPerceivedLatencyView, UPL_MEASURES, FRAME_BUDGET_PARTS,
)


@dataclass
class PlotStyle:
    """Visual styling for render_* functions. Construct once, reuse across plots in an experiment."""
    figsize: Optional[Tuple[int, int]] = None
    ylim_top: float = 0                              # 0 = auto-scale
    plot_kwargs: Dict[str, Any] = field(default_factory=dict)    # → pandas .plot()
    label_kwargs: Dict[str, Any] = field(default_factory=dict)   # → xlabel()/ylabel()
    tick_kwargs: Dict[str, Any] = field(default_factory=dict)    # → xticks()/yticks()
    legend_kwargs: Dict[str, Any] = field(default_factory=dict)  # → ax.legend()
    legend_row_major: bool = False


__all__ = [
    "PlotStyle",
    "plot_simple",
    "plot_pointcounts", "plot_framerates_and_dropped", "plot_framerates_dropped",
    "plot_framerates", "plot_progress", "plot_resources",
    "plot_resource_cpu", "plot_resource_mem", "plot_resource_bandwidth",
    "plot_latencies", "plot_latencies_per_tile",
    "render_latencies", "render_latencies_per_tile",
    "render_resources", "render_resource_cpu", "render_resource_mem", "render_resource_bandwidth",
    "render_framerates", "render_framerates_dropped", "render_framerates_and_dropped",
    "render_pointcounts", "render_progress",
    "publish_plots", "extract_legend",
]


_SCENE_SHADES = ['#f0f0f0', '#ffffff']


def apply_scene_shading(ax: Axes, scenes: Optional[pd.DataFrame], labels: Optional[Callable[[str], str]] = None) -> None:
    """
    Add alternating background shading and scene names to an axes whose x axis is session time.

    :param scenes: A table from DataStore.scenes(). Nothing happens if it is None or empty.
    :param labels: Optionally, a function from scene name to the label to show.
    """
    if scenes is None:
        return
    shade_idx = 0
    for _, row in scenes.iterrows():
        if pd.isna(row['t_end']):
            continue
        ax.axvspan(row['t_start'], row['t_end'], color=_SCENE_SHADES[shade_idx % 2], zorder=0)
        shade_idx += 1
        ax.text(
            (row['t_start'] + row['t_end']) / 2, 0.98, labels(row['name']) if labels else row['name'],
            ha='center', va='top', fontsize=7, color='#888888',
            transform=ax.get_xaxis_transform(),
        )


def plot_simple(datastore: DataStore, *, predicate: Optional[Predicate]=None, title: Optional[str]=None, noshow: bool=False, x: str="sessiontime", fields: List[str]=[], datafilter: Optional[DataFrameFilter]=None, plotargs: Dict[str, Any]={}, show_desc: bool=True) -> Axes:
    """
    Plot data (optionally after converting to pandas.DataFrame).
    output is optional output file (default: show in a window)
    x is name of x-axis field
    fields is list of fields to plot (default: all, except x)
    """
    fields_to_retrieve: Optional[List[str]] = list(fields)
    if fields_to_retrieve and x and x not in fields_to_retrieve:
        fields_to_retrieve.append(x)
    if not fields_to_retrieve:
        fields_to_retrieve = None
    dataframe = datastore.get_dataframe(predicate=predicate, fields=fields_to_retrieve)
    if datafilter:
        dataframe = datafilter(dataframe)
    descr = datastore.describe() if show_desc else None
    return _plot_dataframe(dataframe, title=title, noshow=noshow, x=x, fields=None, descr=descr, plotargs=plotargs)


def _plot_dataframe(dataframe: pd.DataFrame, *, title: Optional[str]=None, noshow: bool=False, x: Any=None, fields: Optional[List[str]]=None, descr: Optional[str]=None, plotargs: Dict[str, Any]={}, interpolate: str='linear') -> Axes:
    if dataframe.empty:
        raise DataStoreError("dataframe is empty, nothing to plot")
    df_tmp = dataframe.interpolate(method=interpolate)  # type: ignore
    if fields:
        plot: Axes = cast(Axes, df_tmp.plot(x=x, y=fields, **plotargs))
    else:
        plot: Axes = cast(Axes, df_tmp.plot(x=x, **plotargs))
    assert plot
    if descr:
        props = dict(boxstyle='round', facecolor='wheat', alpha=0.5)
        plot.text(0.98, 0.98, descr, transform=plot.transAxes, verticalalignment='top', horizontalalignment='right', fontsize='x-small', bbox=props)  # type: ignore
    if title:
        pyplot.title(title)  # type: ignore
    plot.legend(loc='upper left', fontsize='small')  # type: ignore
    if not noshow:
        pyplot.show()  # type: ignore
    return plot


# Lines that lie close together hide each other, mostly through frame-to-frame jitter (#61).
# So noisy lines are drawn smoothed, with the raw values faint behind them; the first line is
# drawn widest and underneath, later ones thinner on top.
#
# How to smooth depends on what the values are:
# - "median" for values of individual frames, such as latencies: a typical value, robust to spikes.
# - "mean" for rates over a stats interval (frames/s, bandwidth, CPU): a time-weighted mean, each
#   value weighted by the time since the previous record. A median of rates is wrong when the
#   values alternate (for example 7.5 and 15 drops/s: the median says 7.5, the real rate is
#   about 10), and only means add up across pipeline stages.
SMOOTHING_WINDOW = "1s"
_RAW_ALPHA = 0.2
_RAW_LINEWIDTH = 0.6
_WIDEST, _THINNEST = 2.6, 0.9
_E2E_LINE_WIDTH = 1.6  # end-to-end-temporal-quality: one width for all directions


def _plot_smoothed(ax: Axes, dataframe: pd.DataFrame, columns: List[str], *, statistic: str, colors: Optional[List[Any]] = None, labels: Optional[List[str]] = None, x: str = "sessiontime") -> None:
    """
    Add columns of a dataframe to ax as smoothed lines with the raw values faint behind them
    (#61). Columns are drawn in the given order: the first widest and underneath. Only the
    smoothed lines get a legend entry. Rows where a column has no value are skipped for that
    column, so columns from different records can share one dataframe. statistic is "median"
    or "mean", see SMOOTHING_WINDOW.
    """
    n = len(columns)
    if colors is None:
        colors = [f"C{i}" for i in range(n)]
    if labels is None:
        labels = columns
    for i, (column, color, label) in enumerate(zip(columns, colors, labels)):
        _plot_one_smoothed(ax, dataframe[x], dataframe[column], statistic=statistic, color=color, width=_smoothed_width(i, n), label=label)


def _smoothed_width(i: int, n: int) -> float:
    """Line width of the i-th of n smoothed lines: the first widest (#61)."""
    return _WIDEST - (_WIDEST - _THINNEST) * i / max(n - 1, 1)


def _plot_one_smoothed(ax: Axes, times: pd.Series, values: pd.Series, *, statistic: str, color: Any, width: float, label: str, linestyle: str = "-") -> None:
    """One line of _plot_smoothed(): raw values faint, rolling median or time-weighted mean on top (#61)."""
    data = pd.DataFrame({"t": times.values, "v": values.values}).dropna().sort_values("t")
    if data.empty:
        return
    indexed = data.set_index(pd.to_timedelta(data["t"], unit="s"))
    if statistic == "median":
        smoothed = indexed["v"].rolling(SMOOTHING_WINDOW, center=True).median()
    elif statistic == "mean":
        # Each value covers the time since the previous record (the first: the typical interval).
        dt = indexed["t"].diff()
        dt = dt.fillna(dt.median() if dt.notna().any() else 1.0)
        weighted = (indexed["v"] * dt).rolling(SMOOTHING_WINDOW, center=True).sum()
        smoothed = weighted / dt.rolling(SMOOTHING_WINDOW, center=True).sum()
    else:
        raise ValueError(f"unknown statistic {statistic!r}")
    ax.plot(data["t"], data["v"], color=color, alpha=_RAW_ALPHA, linewidth=_RAW_LINEWIDTH, linestyle=linestyle, label="_nolegend_")
    ax.plot(data["t"], smoothed.values, color=color, linewidth=width, linestyle=linestyle, label=label)


def _plot_smoothed_dataframe(dataframe: pd.DataFrame, columns: List[str], *, statistic: str, title: Optional[str] = None, descr: Optional[str] = None, figsize: Optional[Tuple[float, float]] = None, colors: Optional[List[Any]] = None, labels: Optional[List[str]] = None, ax: Optional[Axes] = None) -> Axes:
    """Like _plot_dataframe, but with _plot_smoothed() lines (#61)."""
    if dataframe.empty:
        raise DataStoreError("dataframe is empty, nothing to plot")
    if ax is None:
        _, ax = pyplot.subplots(figsize=figsize)
    _plot_smoothed(ax, dataframe, columns, statistic=statistic, colors=colors, labels=labels)
    if descr:
        props = dict(boxstyle='round', facecolor='wheat', alpha=0.5)
        ax.text(0.98, 0.98, descr, transform=ax.transAxes, verticalalignment='top', horizontalalignment='right', fontsize='x-small', bbox=props)  # type: ignore
    if title:
        ax.set_title(title)
    ax.legend(loc='upper left', fontsize='small')
    return ax


def _handle_color(handle) -> Optional[tuple]:
    """Extract normalised RGBA colour from a legend handle for comparison."""
    try:
        if hasattr(handle, 'get_facecolor'):
            color = handle.get_facecolor()
            if hasattr(color, 'ndim') and color.ndim == 2:
                color = color[0]
            return tuple(round(float(c), 3) for c in color[:4])
        if hasattr(handle, 'get_color'):
            return mcolors.to_rgba(handle.get_color())
    except Exception:
        pass
    return None


def publish_plots(
    axes: List[Axes],
    *,
    dirname: Optional[str] = None,
    file_name: Optional[str] = None,
    format: Optional[str] = None,
    dpi: float | Literal["figure"] = "figure",
    showplot: bool = True,
    saveplot: bool = False,
) -> None:
    """Save and/or show a list of axes (and their figures).

    The file extension determines the format. An explicit format must match it.
    Recovers figures from axes preserving order. PDF saves all figures as pages.
    Other formats require a single figure; raises DataStoreError if more than one.
    """
    if saveplot:
        if not dirname:
            raise DataStoreError("publish_plots: saveplot=True requires dirname")
        if not file_name:
            raise DataStoreError("publish_plots: saveplot=True requires file_name")
        extension = os.path.splitext(file_name)[1].removeprefix(".").lower()
        if extension not in FigureCanvasBase.get_supported_filetypes():
            raise DataStoreError(f"publish_plots: missing or unsupported file extension in {file_name!r}")
        if format is not None:
            aliases = {"jpg": "jpeg", "tif": "tiff", "rgba": "raw"}
            requested = format.lower()
            if aliases.get(requested, requested) != aliases.get(extension, extension):
                raise DataStoreError(f"publish_plots: format {format!r} does not match {file_name!r}")
        format = extension
        path = os.path.join(dirname, file_name)
        figs = list(dict.fromkeys(ax.get_figure() for ax in axes))
        if format == "pdf":
            pp = PdfPages(path)
            for fig in figs:
                fig.savefig(pp, bbox_inches='tight', format="pdf", pad_inches=0.05)  # type: ignore
            pp.close()
        else:
            if len(figs) > 1:
                raise DataStoreError(
                    f"publish_plots: cannot save {len(figs)} figures to a single {format} file; "
                    "use a .pdf file or call publish_plots once per figure"
                )
            figs[0].savefig(path, bbox_inches='tight', dpi=dpi, format=format, pad_inches=0.01)  # type: ignore
    if showplot:
        pyplot.show()  # type: ignore


def extract_legend(axes: List[Axes], **legend_kwargs) -> List[Axes]:
    """Remove per-axes legends and create a shared standalone legend axes.

    Collects all legend handles/labels from the given axes; warns if label
    sets are asymmetric across axes (subset is fine, superset is taken);
    raises ValueError if the same label maps to different colours on different
    axes (that would produce a silently wrong shared legend).

    Returns the original axes list with the new legend-only axes appended.
    """
    combined: Dict[str, Any] = {}  # label -> first handle seen

    for ax in axes:
        legend = ax.get_legend()
        if legend is None:
            continue
        for handle, text in zip(legend.legend_handles, legend.get_texts()):
            label = text.get_text()
            if label not in combined:
                combined[label] = handle
            else:
                existing_color = _handle_color(combined[label])
                new_color = _handle_color(handle)
                if existing_color is not None and new_color is not None and existing_color != new_color:
                    raise ValueError(
                        f"extract_legend: label '{label}' has inconsistent colours across axes: "
                        f"{existing_color} vs {new_color}"
                    )

    if combined:
        all_labels = set(combined.keys())
        warned = False
        for ax in axes:
            legend = ax.get_legend()
            ax_labels = {t.get_text() for t in legend.get_texts()} if legend is not None else set()
            if ax_labels and all_labels - ax_labels and not warned:
                warnings.warn(f"extract_legend: some axes are missing labels {all_labels - ax_labels}; using superset")
                warned = True

    for ax in axes:
        legend = ax.get_legend()
        if legend is not None:
            legend.remove()

    fig_legend = pyplot.figure()
    ax_legend: Axes = fig_legend.add_subplot(111)
    ax_legend.axis('off')
    ax_legend.legend(list(combined.values()), list(combined.keys()), loc='center', **legend_kwargs)

    return list(axes) + [ax_legend]


def _apply_style(ax: Axes, style: PlotStyle, *, reverse_legend: bool = False, capitalize_labels: bool = False) -> None:
    """Apply PlotStyle to an axes after rendering: ylim, axis labels, ticks, legend."""
    if style.ylim_top:
        ax.set_ylim(top=style.ylim_top)
    if style.label_kwargs:
        pyplot.xlabel(ax.get_xlabel(), **style.label_kwargs)
        pyplot.ylabel(ax.get_ylabel(), **style.label_kwargs)
    if style.tick_kwargs:
        pyplot.xticks(**style.tick_kwargs)
        pyplot.yticks(**style.tick_kwargs)
    handles, labels = ax.get_legend_handles_labels()
    if capitalize_labels:
        # Only the first letter: str.capitalize() would turn "TCP transfer" into "Tcp transfer".
        labels = [label[:1].upper() + label[1:] for label in labels]
    ncols = style.legend_kwargs.get('ncols', style.legend_kwargs.get('ncol', 1))
    if style.legend_row_major and ncols > 1:
        nrows = -(-len(labels) // ncols)
        reordered_handles: List[Any] = []
        reordered_labels: List[str] = []
        for i in range(ncols):
            for j in range(nrows):
                idx = i + j * ncols
                if idx < len(labels):
                    reordered_handles.append(handles[idx])
                    reordered_labels.append(labels[idx])
        handles, labels = reordered_handles, reordered_labels
    if reverse_legend:
        handles, labels = handles[::-1], labels[::-1]
    legend_kw: Dict[str, Any] = {'loc': 'upper left', 'fontsize': 'small'} | style.legend_kwargs
    ax.legend(handles, labels, **legend_kw)


# ── render_* functions: View → List[Axes] ─────────────────────────────────────
# Pure plot creation: always renders everything (legend, description box, etc.).
# No output control — use publish_plots() for saving/showing.

def _resource_labels(view: ResourceView, suffixes: Dict[str, str]) -> Dict[str, str]:
    """Columns of a ResourceView ending in one of suffixes, mapped to "<role><text>"."""
    return {
        c: f"{c[:-len(suffix)]}{text}"
        for c in view.resources.columns
        for suffix, text in suffixes.items()
        if c != 'sessiontime' and c.endswith(suffix)
    }


def _render_resource(view: ResourceView, labels: Dict[str, str], scale: float, ylabel: str, title: str, style: PlotStyle, *, smoothed: bool = True, ax: Optional[Axes] = None) -> List[Axes]:
    """
    Render some ResourceConsumption columns of a ResourceView, converted to display units (#59).

    labels maps a column to its legend text. The view's data stays in the units VRTrunserver
    logs; only the plotted copy is scaled. Noisy measures are drawn smoothed (#61).
    """
    df = view.resources[['sessiontime'] + list(labels)].rename(columns=labels)
    for column in labels.values():
        df[column] = df[column] * scale
    if smoothed:
        ax = _plot_smoothed_dataframe(df, list(labels.values()), statistic="mean", title=title, descr=view.description, figsize=style.figsize, ax=ax)
    else:
        actual_plotargs = ({} if style.figsize is None else {"figsize": style.figsize}) | style.plot_kwargs
        ax = _plot_dataframe(df, noshow=True, title=title, x="sessiontime", fields=list(labels.values()), descr=view.description, plotargs=actual_plotargs)
    _, top = ax.get_ylim()
    ax.set_ylim(0, top * 1.5)
    ax.set_xlabel("Session time (s)")
    ax.set_ylabel(ylabel)
    _apply_style(ax, style)
    apply_scene_shading(ax, view.scenes)
    return [ax]


def render_resource_cpu(view: ResourceView, *, title: str="CPU usage", style: PlotStyle=PlotStyle()) -> List[Axes]:
    """
    Render CPU usage from a ResourceView: psutil cpu_percent() of the player process, in % of
    one core (so it can exceed 100). Other processes, such as the WebRTC peer, are not included.
    """
    return _render_resource(view, _resource_labels(view, {".cpu": ""}), 1, "CPU (% of one core)", title, style)


def render_resource_mem(view: ResourceView, *, title: str="Memory usage", style: PlotStyle=PlotStyle()) -> List[Axes]:
    """
    Render memory usage from a ResourceView, in GB. The field is psutil memory_info().vms of the
    player process. On Windows that is PagefileUsage, the commit charge (private committed memory,
    "Commit size" in Task Manager); on macOS and Linux it is the virtual memory size, which means
    something else (and is huge on macOS).
    """
    return _render_resource(view, _resource_labels(view, {".mem": ""}), 1e-9, "Memory (GB, committed)", title, style, smoothed=False)


def render_resource_bandwidth(view: ResourceView, *, title: str="Bandwidth usage", style: PlotStyle=PlotStyle()) -> List[Axes]:
    """
    Render bandwidth usage from a ResourceView, in Mbit/s. VRTrunserver logs bytes/s of the whole
    machine (psutil net_io_counters(), all interfaces), not of the player alone.

    For bidirectional sessions one panel per direction, with the sender's sent and the receiver's
    received bandwidth: the two measurements of the same traffic (#61).
    """
    ylabel = "Bandwidth (Mbit/s, whole machine)"
    if not view.directions:
        labels = _resource_labels(view, {".recv_bandwidth": " received", ".sent_bandwidth": " sent"})
        return _render_resource(view, labels, 8e-6, ylabel, title, style)
    figsize = style.figsize or (6.4, 3.6 * len(view.directions))
    fig, axs = pyplot.subplots(len(view.directions), 1, figsize=figsize, sharex=True, sharey=True)
    for ax, (sender, receiver) in zip(axs, view.directions):
        labels = {f"{sender}.sent_bandwidth": f"{sender} sent", f"{receiver}.recv_bandwidth": f"{receiver} received"}
        _render_resource(view, labels, 8e-6, "Bandwidth (Mbit/s)", f"{title}, {sender} → {receiver}", style, ax=ax)
    for ax in axs[:-1]:
        ax.set_xlabel("")
    fig.supylabel(ylabel)
    fig.tight_layout()
    return list(axs)


def render_resources(view: ResourceView, *, style: PlotStyle=PlotStyle()) -> List[Axes]:
    """Render CPU, memory, and bandwidth subplots from a ResourceView."""
    return (render_resource_cpu(view, style=style) +
            render_resource_mem(view, style=style) +
            render_resource_bandwidth(view, style=style))


def _plot_latencies_for_tile(df: pd.DataFrame, tilenum: int, ax: Axes, sender: str="sender", receiver: str="receiver", plotargs: Dict[str, Any]={}) -> Axes:
    fields = [
        f"{sender}.pc.grabber.downsample_ms",
        f"{sender}.pc.grabber.encoder_queue_ms",
        f"{sender}.pc.encoder.encoder_ms",
        f"{sender}.pc.encoder.transmitter_queue_ms",
        f"{receiver}.pc.reader.{tilenum}.receive_ms",
        f"{receiver}.pc.decoder.{tilenum}.decoder_queue_ms",
        f"{receiver}.pc.decoder.{tilenum}.decoder_ms",
        f"{receiver}.pc.renderer.{tilenum}.renderer_queue_ms"
    ]
    todelete: List[str] = []
    for i in range(len(fields)):
        if fields[i] not in df.columns:
            alt = fields[i].replace(f'.{tilenum}.', '.all.')
            if alt in df.columns:
                fields[i] = alt
            else:
                # Only direct TCP readers write receive_ms (#58): its absence is normal.
                if not fields[i].endswith(".receive_ms"):
                    print(f'Warning: missing field {fields[i]} in dataframe')
                todelete.append(fields[i])
    for f in todelete:
        fields.remove(f)
    receive_fields = [f for f in fields if f.endswith(".receive_ms")]
    if receive_fields:
        df = df.rename(columns={receive_fields[0]: TCP_TRANSFER_LABEL})
        fields[fields.index(receive_fields[0])] = TCP_TRANSFER_LABEL
    latency_fields = [
        f"{receiver}.synchronizer.latency_ms",
        f"{receiver}.pc.renderer.{tilenum}.latency_ms",
        f"{receiver}.pc.renderer.{tilenum}.latency_max_ms",
    ]
    ax = df.ffill().plot(x="sessiontime", y=fields, kind="area", colormap="Paired", ax=ax, legend=False, **plotargs)
    df.ffill().plot(x="sessiontime", y=latency_fields, ax=ax, color=["blue", "red", "yellow"], legend=False)
    ax.set_title(f"Per-tile Latency contributions, tile={tilenum}")  # type: ignore
    return ax


def render_latencies_per_tile(view: LatencyPerTileView, *, style: PlotStyle=PlotStyle()) -> List[Axes]:
    """Render per-tile latency subplots from a LatencyPerTileView."""
    fig: Figure
    fig, axs = pyplot.subplots(view.nTiles, 1, sharex=True, sharey=True)  # type: ignore
    if style.figsize is not None:
        fig.set_size_inches(style.figsize)
    else:
        fig.set_figheight(fig.get_figheight() * (view.nTiles - 1))
        fig.set_figwidth(fig.get_figwidth() * 1.5)
    for i in range(view.nTiles):
        _plot_latencies_for_tile(view.per_tile, i, axs[i], sender=view.sender, receiver=view.receiver, plotargs=style.plot_kwargs)
    handles, labels = axs[0].get_legend_handles_labels()
    fig.legend(handles, labels, loc='center right')  # type: ignore
    pyplot.subplots_adjust(right=0.66)
    for ax in axs:
        apply_scene_shading(ax, view.scenes)
    return list(axs)


def render_latencies(view: LatencyView, *, title: str="Latency contributions (ms)", style: PlotStyle=PlotStyle()) -> List[Axes]:
    """
    Render latency contributions from a LatencyView.

    Produces a stacked area plot of pipeline stage durations with end-to-end latency
    line overlays. Optionally overlays disruption events (frame drops, tile switches).
    """
    figsize = style.figsize if style.figsize is not None else (6, 4)
    ax = _plot_dataframe(view.area,
        noshow=True,
        title=title,
        x="sessiontime",
        descr=view.description,
        plotargs=dict(kind="area", colormap="Paired", figsize=figsize) | style.plot_kwargs,
    )
    # Drawn in this order, the first widest and underneath (#61): the synchronizer target,
    # which "oldest on screen" should lie on, then the renderer lines, then voice. Gold rather
    # than yellow, because faint yellow raw values are invisible on white.
    lines = [
        ("synchronizer latency", "blue"),
        (view.max_latency_column, "gold"),
        (view.min_latency_column, "red"),
        ("voice latency", "green"),
    ]
    lines = [(column, color) for column, color in lines if column in view.end2end.columns]
    _plot_smoothed(ax, view.end2end, [column for column, _ in lines], statistic="median", colors=[color for _, color in lines])
    if view.framedrops is not None:
        view.framedrops.plot(x='sessiontime', y=['PC Drop event'], marker='|', linestyle='None', color='red', ax=ax, zorder=4)
    if view.tileswitches is not None:
        view.tileswitches.plot(x='sessiontime', y=['Tile switch event'], marker='x', linestyle='None', color='blue', ax=ax, zorder=5)
    maxima = [view.end2end[column].max() for column, _ in lines]
    max_latency = max((m for m in maxima if not pd.isna(m)), default=0)
    ax.set_ylim(0, max_latency * 1.1)  # auto-scale; _apply_style overrides top if ylim_top is set
    ax.set_xlim(left=0)
    pyplot.xlabel("Session time (s)")
    pyplot.ylabel("Latency (ms)")
    _apply_style(ax, style, reverse_legend=True, capitalize_labels=True)
    apply_scene_shading(ax, view.scenes)
    if view.drops is None:
        return [ax]
    if style.figsize is None:
        ax.figure.set_figheight(ax.figure.get_figheight() * 1.3)
    strip = _render_drop_strip(ax, view.drops, end=float(view.end2end["sessiontime"].max()))
    apply_scene_shading(strip, view.scenes)
    return [ax, strip]


# Colours of the point cloud stages in the drop strip (#53), in views.PC_STAGES order.
_STAGE_COLORS = dict(zip([name for _, _, name in PC_STAGES],
                         ["tab:purple", "tab:green", "tab:pink", "tab:orange", "tab:brown", "tab:olive", "tab:red"]))


def _render_drop_strip(ax: Axes, drops: pd.DataFrame, *, end: float) -> Axes:
    """
    Add a strip under ax with the dropped frames of the media path per second, stacked per
    stage and reason (#53). With no drops it says so, so an empty strip can't be mistaken for
    missing data.
    """
    strip = make_axes_locatable(ax).append_axes("bottom", size="22%", pad=0.45, sharex=ax)
    ax.set_xlabel("")
    strip.set_xlabel("Session time (s)")
    strip.set_ylabel("dropped/s", fontsize="small")
    if drops.empty:
        strip.text(0.5, 0.5, "no frames dropped", transform=strip.transAxes, ha="center", va="center", fontsize="small")
        strip.set_yticks([])
        return strip
    order = {name: i for i, (_, _, name) in enumerate(PC_STAGES)}
    keys = sorted(set(zip(drops["stage"], drops["reason"])), key=lambda k: (order.get(k[0], 99), k[1]))
    bins = np.arange(0, max(end, float(drops["sessiontime"].max())) + 1.0, 1.0)
    bottom = np.zeros(len(bins) - 1)
    for stage, reason in keys:
        times = drops[(drops["stage"] == stage) & (drops["reason"] == reason)]["sessiontime"]
        counts, _ = np.histogram(times, bins=bins)
        strip.bar(bins[:-1], counts, width=1.0, bottom=bottom, align="edge", color=_STAGE_COLORS.get(stage, "gray"),
                  label=f"{stage} ({reason}): {len(times)}")
        bottom += counts
    strip.legend(fontsize="x-small", loc="upper right")
    return strip


def render_framerates(view: FramerateView, *, title: str="Frames per second", style: PlotStyle=PlotStyle()) -> List[Axes]:
    """
    Render frames-per-second from a FramerateView. The stages lie on top of each other when all
    is well, so they are drawn smoothed, in pipeline order, the first widest (#61). The
    synchronizer is left out: its fps counts its calls, one per Unity frame, so it is the render
    rate rather than a point cloud rate (render_render_rate(), #63).
    """
    columns = [c for c in view.fps.columns if c not in ('sessiontime', _SYNCHRONIZER_COLUMN)]
    ax = _plot_smoothed_dataframe(view.fps, columns, statistic="mean", title=title, descr=view.description, figsize=style.figsize)
    ax.set_xlabel("Session time (s)")
    _apply_style(ax, style)
    apply_scene_shading(ax, view.scenes)
    return [ax]


def render_framerates_dropped(view: FramerateView, *, title: str="Dropped and skipped frames per second", style: PlotStyle=PlotStyle()) -> List[Axes]:
    """
    Render dropped and skipped frames per second from a FramerateView: drops are frames lost
    without anyone choosing to, skips are frames a preparer deliberately didn't use to catch up
    (cwi-dis/VR2Gather#457, #53). Rates, so smoothed with a time-weighted mean (#61).
    """
    columns = [c for c in view.fps_dropped.columns if c != 'sessiontime']
    ax = _plot_smoothed_dataframe(view.fps_dropped, columns, statistic="mean", title=title, descr=view.description, figsize=style.figsize)
    ax.set_xlabel("Session time (s)")
    ax.set_ylabel("frames/s")
    _apply_style(ax, style)
    apply_scene_shading(ax, view.scenes)
    return [ax]


_SYNCHRONIZER_COLUMN = "synchronizer"


def render_render_rate(view: FramerateView, *, title: str="Unity frames per second (render rate)", style: PlotStyle=PlotStyle()) -> List[Axes]:
    """
    Render the synchronizer's calls per second, one per Unity frame: the player's render rate.
    Not a point cloud rate. Without a headset it depends on the display: about 2000 per second
    with no active display, about 32 with a Remote Desktop session (cwi-dis/VR2Gather#473).
    Empty list if the view has no synchronizer column.
    """
    if _SYNCHRONIZER_COLUMN not in view.fps.columns:
        return []
    ax = _plot_smoothed_dataframe(view.fps, [_SYNCHRONIZER_COLUMN], statistic="mean", title=title, descr=view.description,
                                  figsize=style.figsize, labels=["Unity frames per second (synchronizer calls)"])
    ax.set_xlabel("Session time (s)")
    ax.set_ylim(bottom=0)
    _apply_style(ax, style)
    apply_scene_shading(ax, view.scenes)
    return [ax]


def render_framerates_and_dropped(view: FramerateView, *, style: PlotStyle=PlotStyle()) -> List[Axes]:
    """Render point cloud fps, dropped and skipped fps, and the render rate, one page each, from a FramerateView."""
    return render_framerates(view, style=style) + render_framerates_dropped(view, style=style) + render_render_rate(view, style=style)


def render_pointcounts(view: PointcountView, *, title: str="Receiver point counts", style: PlotStyle=PlotStyle()) -> List[Axes]:
    """Render receiver point counts from a PointcountView."""
    actual_plotargs = ({} if style.figsize is None else {"figsize": style.figsize}) | style.plot_kwargs
    ax = _plot_dataframe(view.pointcounts, noshow=True, title=title, x="sessiontime", descr=view.description, plotargs=actual_plotargs)
    _, top = ax.get_ylim()
    ax.set_ylim(0, top * 1.5)
    _apply_style(ax, style)
    apply_scene_shading(ax, view.scenes)
    return [ax]


def render_progress(view: ProgressView, *, title: str="Pointcloud Progress", style: PlotStyle=PlotStyle()) -> List[Axes]:
    """Render point cloud pipeline progress from a ProgressView."""
    df = view.progress
    columns = [c for c in df.columns if c != 'sessiontime']
    ax = None
    for y in columns:
        color = 'black'
        marker = None
        markevery = 100
        markoffset = 0
        if '.0' in y:
            color = 'red'
            markoffset = 20
        elif '.1' in y:
            color = 'blue'
            markoffset = 40
        elif '.2' in y:
            color = 'green'
            markoffset = 60
        elif '.3' in y:
            color = 'purple'
            markoffset = 80
        if '.encoder' in y:
            marker = '+'
            markoffset += 3
        elif '.writer' in y:
            marker = '>'
            markoffset += 6
        elif '.decoder' in y:
            marker = 'o'
            markoffset += 9
        elif '.preparer' in y:
            marker = '<'
            markoffset += 12
        elif '.reader' in y:
            marker = '*'
            markoffset += 15
        series = df.loc[:, ["sessiontime", y]]
        ax = series.ffill().plot(x="sessiontime", marker=marker, markevery=(markoffset, markevery), color=color, alpha=0.5, ax=ax, **style.plot_kwargs)
    assert ax
    if style.figsize is not None:
        ax.get_figure().set_size_inches(style.figsize)  # type: ignore
    props = dict(boxstyle='round', facecolor='wheat', alpha=0.5)
    ax.text(0.98, 0.98, view.description, transform=ax.transAxes, verticalalignment='top', horizontalalignment='right', fontsize='x-small', bbox=props)  # type: ignore
    ax.set_title(title)  # type: ignore
    _apply_style(ax, style)
    apply_scene_shading(ax, view.scenes)
    return [ax]


# ── plot_* convenience wrappers: DataStore → List[Axes] ───────────────────────
# Each calls extract_*() + render_*() + publish_plots().
# Signatures are kept backward-compatible; styling params are bridged to PlotStyle.

def plot_pointcounts(ds: DataStore, dirname: Optional[str]=None, showplot: bool=True, saveplot: bool=False) -> List[Axes]:
    axes = render_pointcounts(extract_pointcounts(ds))
    publish_plots(axes, dirname=dirname, file_name="pointcounts.pdf", showplot=showplot, saveplot=saveplot)
    return axes

def plot_resource_cpu(ds: DataStore) -> List[Axes]:
    return render_resource_cpu(extract_resources(ds))

def plot_resource_mem(ds: DataStore) -> List[Axes]:
    return render_resource_mem(extract_resources(ds))

def plot_resource_bandwidth(ds: DataStore) -> List[Axes]:
    return render_resource_bandwidth(extract_resources(ds))

def plot_resources(ds: DataStore, dirname: Optional[str]=None, showplot: bool=True, saveplot: bool=False) -> List[Axes]:
    axes = render_resources(extract_resources(ds))
    publish_plots(axes, dirname=dirname, file_name="resources.pdf", showplot=showplot, saveplot=saveplot)
    return axes

def plot_latencies_per_tile(ds: DataStore, dirname: Optional[str]=None, showplot: bool=True, saveplot: bool=False) -> List[Axes]:
    axes = render_latencies_per_tile(extract_latencies_per_tile(ds))
    publish_plots(axes, dirname=dirname, file_name="latencies-per-tile.pdf", showplot=showplot, saveplot=saveplot)
    return axes

def plot_latencies(ds: DataStore, dpi: float|Literal["figure"]="figure", format: Optional[str]=None, file_name: str="latencies.pdf", title: str="Latency contributions (ms)", label_dict: Dict[str, Any]={}, tick_dict: Dict[str, Any]={}, legend_dict: Dict[str, Any]={}, labelspacing: float=0.5, ncols: int=1, use_row_major: bool=False, dirname: Optional[str]=None, showplot: bool=True, saveplot: bool=False, max_y: float=0, figsize: Tuple[int, int]=(6, 4), show_disruptions: bool=False, plotargs: Dict[str, Any]={}) -> List[Axes]:
    legend_kwargs: Dict[str, Any] = {'labelspacing': labelspacing, 'ncols': ncols}
    if legend_dict:
        legend_kwargs['prop'] = legend_dict
    style = PlotStyle(
        figsize=figsize,
        ylim_top=max_y,
        plot_kwargs=plotargs,
        label_kwargs=label_dict,
        tick_kwargs=tick_dict,
        legend_kwargs=legend_kwargs,
        legend_row_major=use_row_major,
    )
    axes = render_latencies(extract_latencies(ds, show_framedrops=show_disruptions, show_tileswitches=show_disruptions), title=title, style=style)
    publish_plots(axes, dirname=dirname, file_name=file_name, format=format, dpi=dpi, showplot=showplot, saveplot=saveplot)
    return axes

def plot_framerates(ds: DataStore, plotargs: Dict[str, Any]={}) -> List[Axes]:
    return render_framerates(extract_framerates(ds), style=PlotStyle(plot_kwargs=plotargs))

def plot_framerates_dropped(ds: DataStore, plotargs: Dict[str, Any]={}) -> List[Axes]:
    return render_framerates_dropped(extract_framerates(ds), style=PlotStyle(plot_kwargs=plotargs))

def plot_framerates_and_dropped(ds: DataStore, dirname: Optional[str]=None, showplot: bool=True, saveplot: bool=False, plotargs: Dict[str, Any]={}) -> List[Axes]:
    axes = render_framerates_and_dropped(extract_framerates(ds), style=PlotStyle(plot_kwargs=plotargs))
    publish_plots(axes, dirname=dirname, file_name="framerates.pdf", showplot=showplot, saveplot=saveplot)
    return axes

def plot_progress(ds: DataStore, dirname: Optional[str]=None, showplot: bool=True, saveplot: bool=False, plotargs: Dict[str, Any]={}) -> List[Axes]:
    axes = render_progress(extract_progress(ds), style=PlotStyle(plot_kwargs=plotargs))
    publish_plots(axes, dirname=dirname, file_name="progress.pdf", showplot=showplot, saveplot=saveplot)
    return axes


# ── Register renderers ─────────────────────────────────────────────────────────

def render_voice(view: VoiceView, *, title: str="Voice activity", style: PlotStyle=PlotStyle()) -> List[Axes]:
    """Render voice levels per role from a VoiceView."""
    figsize = style.figsize or (14, 4)
    fig, ax = pyplot.subplots(figsize=figsize)

    apply_scene_shading(ax, view.scenes)

    level_cols = [c for c in view.voice_levels.columns if c != 'sessiontime']
    for col in level_cols:
        role = col.removesuffix('.level')
        sub = view.voice_levels[['sessiontime', col]].dropna()
        ax.plot(sub['sessiontime'], sub[col],
                color=view.role_colors[role], linewidth=0.8, label=view.labels[role])

    ax.set_xlabel("Session time (s)")
    ax.set_ylabel("Voice level")
    ax.set_ylim(0, 1)
    ax.set_title(f"{title} — {view.description}")
    if len(level_cols) > 1:
        ax.legend()
    return [ax]


def render_gaze(view: GazeView, *, title: str="Gaze activity", style: PlotStyle=PlotStyle()) -> List[Axes]:
    """Render a timeline of gaze segments per target from a GazeView."""
    all_targets = sorted(view.segments['target'].unique()) if not view.segments.empty else []
    target_idx = {t: i for i, t in enumerate(all_targets)}
    n_targets = len(all_targets)
    n_roles = len(view.roles)

    bar_height = 0.8 / max(n_roles, 1)
    offsets = [i * bar_height - (n_roles - 1) * bar_height / 2 for i in range(n_roles)]

    figsize = style.figsize or (14, max(3, n_targets * 0.6 + 1))
    fig, ax = pyplot.subplots(figsize=figsize)

    apply_scene_shading(ax, view.scenes)

    for _, seg in view.segments.iterrows():
        y = target_idx[seg['target']] + offsets[view.roles.index(seg['role'])]
        ax.barh(y, seg['t_end'] - seg['t_start'], left=seg['t_start'],
                height=bar_height * 0.85,
                color=view.role_colors[seg['role']], align='center', zorder=2)

    ax.set_yticks(range(n_targets))
    ax.set_yticklabels([t.replace('GazeTarget_', '') for t in all_targets], fontsize=8)
    ax.set_xlabel("Session time (s)")
    ax.set_ylim(-0.5, n_targets - 0.5)
    ax.set_title(f"{title} — {view.description}")

    if n_roles > 1:
        legend_patches = [mpatches.Patch(color=view.role_colors[r], label=view.labels[r]) for r in view.roles]
        ax.legend(handles=legend_patches, loc='lower right')

    return [ax]


def render_end_to_end_temporal_quality(view: EndToEndTemporalQualityView, *, title: str="End-to-end temporal quality", style: PlotStyle=PlotStyle()) -> List[Axes]:
    """Render one latency panel and one continuity panel per medium from an EndToEndTemporalQualityView."""
    media = [m for m in CONTINUITY_MEASURES if m in set(view.continuity["medium"])]
    n_panels = 1 + len(media)
    figsize = style.figsize or (14, 3 * n_panels)
    fig, axes = pyplot.subplots(n_panels, 1, figsize=figsize, sharex=True)
    axes = list(axes)
    linestyles = {"voice": "-", "point cloud": "--"}

    for ax in axes:
        apply_scene_shading(ax, view.scenes)

    def plot_lines(ax: Axes, table: pd.DataFrame, with_medium: bool) -> None:
        for (sender, receiver, medium), line in table.groupby(["sender", "receiver", "medium"], sort=False):
            label = f"{view.labels[sender]} → {view.labels[receiver]}"
            if with_medium:
                label += f" {medium}"
                # Only old logs say which statistic, see views.LATENCY_STATISTICS (#54).
                statistic = line["statistic"].iloc[0] if "statistic" in line else ""
                if statistic:
                    label += f" ({statistic})"
            # Smoothed (#61), all the same width: directions are peers, told apart by colour,
            # media by line style. Different widths are only for lines of one direction that
            # should coincide, as in latency-contributions.
            _plot_one_smoothed(ax, line["sessiontime"], line["value"], statistic="median" if with_medium else "mean", color=view.role_colors[sender],
                               width=_E2E_LINE_WIDTH, label=label, linestyle=linestyles[medium])
        ax.legend()

    plot_lines(axes[0], view.latency, True)
    axes[0].set_ylabel("End-to-end latency (ms)")
    heading = f"{title} — {view.description}"
    if view.clock_desync:
        heading += f"\n{view.clock_desync}"
    axes[0].set_title(heading)
    for ax, medium in zip(axes[1:], media):
        plot_lines(ax, view.continuity[view.continuity["medium"] == medium], False)
        ax.set_ylabel(CONTINUITY_MEASURES[medium])
    axes[-1].set_xlabel("Session time (s)")
    return axes


# Colours of the frame budget parts (#63), in FRAME_BUDGET_PARTS order: rendered green, losses
# coloured like their stage in the drop strip (#53), unaccounted grey.
_BUDGET_COLORS = {
    "rendered": "tab:green",
    "unused at the capturer": "plum",
    "dropped at the capturer": "tab:purple",
    "dropped at the encoder": "yellowgreen",
    "not sent (peer not ready, refused)": "tab:pink",
    "lost in the network": "tab:red",
    "lost in the connector": "salmon",
    "dropped at the receiver": "tab:orange",
    "dropped at the decoder": "tab:brown",
    "skipped or dropped at the preparer": "tab:olive",
    "unaccounted": "lightgray",
}


def _render_frame_budget(ax: Axes, values: Callable[[str], pd.DataFrame], *, show_legend: bool) -> None:
    """
    The frame budget pane (#63): a stacked area of the frames rendered and of each loss, per
    second, under a line for the frames captured. Only parts that occur get a legend entry.
    """
    parts = []
    for measure, _, _ in FRAME_BUDGET_PARTS:
        v = values(measure)
        if not v.empty:
            parts.append((measure, v.set_index("sessiontime")["value"]))
    if not parts:
        return
    index = parts[0][1].index
    stacked = [p.reindex(index).fillna(0).values for _, p in parts]
    labels = [m if (m == "rendered" or p.max() > 0) else "_nolegend_" for m, p in parts]
    ax.stackplot(index, stacked, labels=labels, colors=[_BUDGET_COLORS.get(m, "gray") for m, _ in parts], alpha=0.85, linewidth=0)
    captured = values("captured")
    ax.plot(captured["sessiontime"], captured["value"], color="black", linewidth=1.2, label="captured")
    ax.set_ylim(bottom=0)
    if show_legend:
        ax.legend(loc="center left", bbox_to_anchor=(1.01, 0.5), fontsize="x-small")


def render_user_perceived_latency(view: UserPerceivedLatencyView, *, title: str = "User-perceived latency", style: PlotStyle = PlotStyle()) -> List[Axes]:
    """
    Render a UserPerceivedLatencyView (#63): per direction a column of four panes: picture age
    (synchronizer target, oldest and youngest on screen), oldest − target, spread (oldest −
    youngest), and the frame budget (frames captured; how many were rendered and where the others
    were lost). Each row has the same y range in all
    directions, so they can be compared at a glance.
    """
    panes = list(dict.fromkeys(pane for _, pane, _ in UPL_MEASURES))
    units = {pane: unit for _, pane, unit in UPL_MEASURES}
    ylabels = {"picture age": "Picture age (ms)", "oldest − target": "oldest − target\n(ms)",
               "spread": "oldest − youngest\n(ms)", "frame budget": "frames\n(per second)"}
    # The target widest and underneath: oldest on screen should lie on it (#61).
    lines = {"synchronizer target": "blue", "oldest on screen": "gold", "youngest on screen": "red"}
    n = len(view.directions)
    figsize = style.figsize or (6.5 * n, 9)
    fig, axs = pyplot.subplots(len(panes), n, figsize=figsize, sharex=True, sharey="row", squeeze=False,
                               gridspec_kw={"height_ratios": [3] + [1] * (len(panes) - 1)})
    for col, (sender, receiver) in enumerate(view.directions):
        mine = view.measures[(view.measures["sender"] == sender) & (view.measures["receiver"] == receiver)]

        def values(measure: str) -> pd.DataFrame:
            return mine[mine["measure"] == measure]

        ax = axs[0][col]
        for i, (measure, color) in enumerate(lines.items()):
            v = values(measure)
            _plot_one_smoothed(ax, v["sessiontime"], v["value"], statistic="median", color=color,
                               width=_smoothed_width(i, len(lines)), label=measure)
        ax.set_title(f"{sender} → {receiver}")
        ax.legend(loc="lower right", fontsize="small")
        ax.set_ylim(bottom=0)
        for row, (measure, color, statistic) in enumerate([
            ("oldest on screen − synchronizer target", "black", "median"),
            ("spread", "purple", "median"),
        ], start=1):
            v = values(measure)
            _plot_one_smoothed(axs[row][col], v["sessiontime"], v["value"], statistic=statistic, color=color, width=1.5, label=measure)
        _render_frame_budget(axs[3][col], values, show_legend=(col == len(view.directions) - 1))
        axs[1][col].axhline(0, color="gray", linewidth=0.8)
        axs[-1][col].set_xlabel("Session time (s)")
        for row, pane in enumerate(panes):
            # Scene names only in the top pane: the panes below share its x axis.
            apply_scene_shading(axs[row][col], view.scenes, labels=None if row == 0 else (lambda name: ""))
            if col == 0:
                axs[row][col].set_ylabel(ylabels.get(pane, f"{pane} ({units[pane]})"), fontsize="small" if row else None)
    props = dict(boxstyle='round', facecolor='wheat', alpha=0.5)
    axs[0][-1].text(0.98, 0.98, view.description, transform=axs[0][-1].transAxes, verticalalignment='top',
                    horizontalalignment='right', fontsize='x-small', bbox=props)
    fig.suptitle(title)
    fig.tight_layout()
    return [ax for row in axs for ax in row]


LatencyView.register_renderer(render_latencies)
LatencyPerTileView.register_renderer(render_latencies_per_tile)
ResourceView.register_renderer(render_resources)
FramerateView.register_renderer(render_framerates_and_dropped)
PointcountView.register_renderer(render_pointcounts)
ProgressView.register_renderer(render_progress)
VoiceView.register_renderer(render_voice)
GazeView.register_renderer(render_gaze)
EndToEndTemporalQualityView.register_renderer(render_end_to_end_temporal_quality)
UserPerceivedLatencyView.register_renderer(render_user_perceived_latency)
