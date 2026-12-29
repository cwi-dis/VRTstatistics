"""Save plots for each run in a variant directory.

    python create_plots.py path/to/variant
    python create_plots.py path/to/variant --all
"""

import argparse
import sys
from json import JSONDecodeError
from pathlib import Path

import matplotlib.pyplot as plt

from VRTstatistics.datastore import DataStore, DataStoreError
from VRTstatistics.plots import PlotStyle, publish_plots
from VRTstatistics.views import LatencyView, ProgressView, ResourceView, View
from vrts_peak_cpu import PeakCPUView  # Importing the module registers the view.


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("variant", type=Path, help="Directory containing run-* directories")
    parser.add_argument("--all", action="store_true", help="Try every registered view")
    args = parser.parse_args()

    # One style for the whole experiment. The registry includes our custom view.
    style = PlotStyle(figsize=(8, 5), legend_kwargs=dict(bbox_to_anchor=(1, 1)))
    views = View._registry.values() if args.all else (LatencyView, ResourceView, PeakCPUView)
    inputs = sorted(args.variant.glob("run-*/combined.json"))
    if not inputs:
        parser.error(f"No run-*/combined.json files under {args.variant}")

    for path in inputs:
        ds = DataStore(str(path))
        try:
            ds.load()
        except (JSONDecodeError, DataStoreError) as exc:
            print(f"Skipping {path}: {exc}", file=sys.stderr)
            continue
        output = path.parent / "plots"
        output.mkdir(exist_ok=True)

        for view_type in views:
            try:
                # For LatencyView these call extract_latencies and render_latencies.
                view = view_type.extract(ds)
                # The progress renderer requires at least one packet counter.
                if isinstance(view, ProgressView) and not set(view.progress.columns) - {"sessiontime"}:
                    raise DataStoreError("no packet counters")
                axes = view.render(style=style)
                if not any(ax.has_data() for ax in axes):
                    raise DataStoreError("nothing to plot")
                filename = view_type.default_filename or f"{view_type.name}.pdf"
                publish_plots(axes, dirname=str(output), file_name=filename,
                              saveplot=True, showplot=False)
                print(output / filename)
            except (DataStoreError, KeyError) as exc:
                # A run may have only one tile or lack a column such as CPU usage.
                print(f"{path.parent}: skipping {view_type.name}: {exc}", file=sys.stderr)
            finally:
                plt.close("all")


if __name__ == "__main__":
    main()
