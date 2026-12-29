"""An experiment module usable with VRTstatistics-plot --module vrts_peak_cpu."""

from dataclasses import dataclass
from typing import ClassVar

import matplotlib.pyplot as plt
import pandas as pd

from VRTstatistics.datastore import DataStore, DataStoreError
from VRTstatistics.plots import PlotStyle
from VRTstatistics.views import View


@dataclass
class PeakCPUView(View):
    """Peak player CPU usage per role during the session."""
    name: ClassVar[str] = "peak-cpu"
    default_filename: ClassVar[str] = "peak-cpu.pdf"
    peaks: pd.Series


def extract_peak_cpu(ds: DataStore) -> PeakCPUView:
    samples = ds.get_dataframe(
        predicate='record.get("component") == "ResourceConsumption" and "cpu" in record '
                  'and "role" in record and record.get("sessiontime", -1) >= 0',
        fields=["role", "cpu"],
    )
    if samples.empty:
        raise DataStoreError("no CPU samples during the session")
    peaks = samples.groupby("role")["cpu"].max()
    return PeakCPUView(description=ds.describe(), peaks=peaks)


def render_peak_cpu(view: PeakCPUView, *, style: PlotStyle = PlotStyle(),
                    title: str = "Peak player CPU usage") -> list:
    _, ax = plt.subplots(figsize=style.figsize)
    bars = ax.bar(view.peaks.index, view.peaks.values)
    ax.bar_label(bars, fmt="%.1f")
    ax.margins(y=0.12)
    ax.set_title(title)
    ax.set_ylabel("CPU (% of one core)", **style.label_kwargs)
    return [ax]


PeakCPUView.register_extractor(extract_peak_cpu)
PeakCPUView.register_renderer(render_peak_cpu)
