"""
Common checks for a per-experiment checker script, such as TrolleyExperiment's
vrts_session_check.py.

Each check takes a DataStore and its parameters, and returns a list of messages
describing what it found. The checker decides which checks to run, with which
values, and whether a message is an error or a warning.
"""
import os
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Sequence, Tuple

from .datastore import DataStore, DataStoreError, DataStoreRecord

__all__ = [
    "check_clock_desync",
    "check_start_time_spread",
    "check_session_end",
    "check_referenced_files",
    "check_required_records",
    "check_scenes",
    "Funnel",
    "FunnelStage",
    "frame_accounting",
    "report_frame_accounting",
    "check_drops",
    "check_unaccounted",
    "check_unused",
    "check_unity_logs",
    "UNUSED_GRACE_S",
]


def _component_type(record: DataStoreRecord) -> str:
    """Return the name of a record's component without its instance number."""
    return str(record.get("component", "")).split("#")[0]


def check_clock_desync(ds: DataStore, max_ms: float = 30) -> List[str]:
    """Report roles whose clock differs from the orchestrator's by more than max_ms."""
    desyncs = ds.session_metadata.get("desyncs")
    if not desyncs:
        return ["no clock desync information in session metadata"]
    return [
        f"{role}: clock differs {desync * 1000:.0f} ms from orchestrator (allowed: {max_ms:g} ms)"
        for role, desync in desyncs.items()
        if abs(desync) * 1000 > max_ms
    ]


def check_start_time_spread(ds: DataStore, max_s: float = 1) -> List[str]:
    """Report if the roles joined the session more than max_s apart."""
    starts: Dict[str, float] = {}
    for record in ds.data:
        if record.get("component") == "SessionPlayerManager" and record["role"] not in starts:
            starts[record["role"]] = record["sessiontime"]
    missing = [role for role in ds.roles() if role not in starts]
    if missing:
        return [f"{role}: no session start record" for role in missing]
    spread = max(starts.values()) - min(starts.values())
    if spread > max_s:
        return [f"roles started the session {spread:.1f} s apart (allowed: {max_s:g} s): {starts}"]
    return []


def check_session_end(ds: DataStore) -> List[str]:
    """Report roles whose log doesn't show the end of the session."""
    ended = {
        record["role"] for record in ds.data
        if record.get("component") == "OrchestratorController" and "stopping" in record
    }
    return [f"{role}: no end of session in log" for role in ds.roles() if role not in ended]


def check_referenced_files(ds: DataStore, fields: List[str]) -> List[str]:
    """
    Report files that stats records refer to but that weren't collected.

    :param fields: What to look at, as "Component.field", e.g. "RecordUserVoice.filename".
    """
    wanted = {tuple(field.split(".", 1)) for field in fields}
    problems: Dict[str, None] = {}  # A file is usually mentioned by several records
    for record in ds.data:
        for component, field in wanted:
            if _component_type(record) == component and field in record:
                try:
                    ds.resolve_file(record, field)
                except DataStoreError as e:
                    problems[str(e)] = None
    return list(problems)


def check_required_records(ds: DataStore, required: Dict[str, int]) -> List[str]:
    """
    Report roles with fewer records of a component than required. This catches what
    check_referenced_files can't: a file that was never started has no record.

    :param required: Minimum number of records per role, by component, e.g. {"Questionnaire": 3}.
    """
    problems = []
    for role in ds.roles():
        for component, minimum in required.items():
            count = sum(1 for r in ds.data if r["role"] == role and _component_type(r) == component)
            if count < minimum:
                problems.append(f"{role}: {count} {component} records (required: at least {minimum})")
    return problems


def check_scenes(ds: DataStore, required: Sequence[str] = ()) -> List[str]:
    """
    Report scenes that are missing for a role, that weren't finished, or that roles disagree on.

    :param required: Names of the scenes that every role must have.
    """
    problems = []
    names = {}
    for role in ds.roles():
        scenes = ds.scenes(role)
        names[role] = list(scenes["name"])
        problems += [f"{role}: no scene {name}" for name in required if name not in names[role]]
        problems += [f"{role}: scene {name} wasn't finished" for name in scenes[scenes["t_end"].isna()]["name"]]
    if len({tuple(n) for n in names.values()}) > 1:
        problems.append(f"roles went through different scenes: {names}")
    return problems


# ── Frame accounting (#57) ──────────────────────────────────────────────────────
#
# A funnel per direction and tile: how many frames each point cloud stage handled, and between
# two stages how many were lost and why. "Unaccounted" is what no counter explains; a few frames
# at the start and end of a session (still on their way when it stops) are normal.
#
# Totals of the stats records' n_* counters and of the drop records (cwi-dis/VR2Gather#457,
# cwi-dis/VR2Gather#463), within the session's scenes, so not the login scene.

# The count each stage reports: (role part, name shown, counter).
_FUNNEL_STAGES = [
    ("pc.grabber", "capturer", "n_pointclouds"),
    ("pc.encoder", "encoder", "n_pointclouds"),
    ("pc.writer", "transmitter", "n_packets"),
    ("pc.reader", "receiver", "n_packets"),
    ("pc.decoder", "decoder", "n_pointclouds"),
    ("pc.renderer", "renderer", "n_pointclouds"),
]
# What explains the losses between a stage and the next one: (role part, counter, text). A counter
# "drop:<reason>" is the number of drop records with that reason. The WebRTC writer's n_unused are
# frames from before the peer was ready, which never reach its n_packets.
_FUNNEL_LOSSES: Dict[str, List[Tuple[str, str, str]]] = {
    "capturer": [("pc.grabber", "drop:full", "dropped, encoder queue full"),
                 ("pc.grabber", "n_unused", "unused (no consumer, such as the login scene's pipeline)")],
    "encoder": [("pc.encoder", "drop:full", "dropped, transmitter queue full"),
                ("pc.writer", "n_unused", "before the peer was ready")],
    "transmitter": [("pc.writer", "drop:send", "refused by the connector"),
                    ("pc.reader", "n_incomplete", "incomplete (network)"),
                    ("pc.reader", "n_missing", "missing (network)"),
                    ("pc.reader", "n_skipped", "skipped (connector)"),
                    ("pc.reader", "n_late", "late (connector)")],
    "receiver": [("pc.reader", "drop:full", "dropped, decoder queue full")],
    "decoder": [("pc.decoder", "drop:full", "dropped, preparer queue full"),
                ("pc.preparer", "n_skipped", "skipped to catch up (preparer)"),
                ("pc.preparer", "drop:full", "dropped (preparer)")],
}
# Stages shared by all tiles; from the transmitter on, each tile has its own components.
_SHARED_STAGES = ("pc.grabber", "pc.encoder")
# Seconds after a scene's end in which final stats records still count.
_SCENE_END_MARGIN = 2.0


def _funnel_totals(ds: DataStore, sender: str, receiver: str) -> Dict[Tuple[str, Optional[str]], Dict[str, int]]:
    """Totals per (role part, tile) of the n_* counters and drop records of one direction."""
    windows = {}
    for role in (sender, receiver):
        scenes = ds.scenes(role)
        windows[role] = [(row.t_start, (row.t_end if row.t_end == row.t_end else float("inf")) + _SCENE_END_MARGIN)
                         for row in scenes.itertuples()]
    totals: Dict[Tuple[str, Optional[str]], Dict[str, int]] = defaultdict(lambda: defaultdict(int))
    for record in ds.data:
        role_str = str(record.get("component_role", ""))
        side = sender if role_str.startswith(sender + ".") else receiver if role_str.startswith(receiver + ".") else None
        if side is None:
            continue
        t = record.get("sessiontime")
        if t is None or not any(start <= t <= end for start, end in windows[side]):
            continue
        rest = role_str[len(side) + 1:]
        for part, _, _ in _FUNNEL_STAGES + [("pc.preparer", "", "")]:
            if (side == sender) != (part in ("pc.grabber", "pc.encoder", "pc.writer")):
                continue
            if rest == part or rest.startswith(part + "."):
                tile = rest[len(part) + 1:] or None
                if part == "pc.encoder" and "stream" in record:
                    tile = str(record["stream"])  # Encoder drop records say which output stream
                counts = totals[(part, tile)]
                if record.get("drop") == 1:
                    counts[f"drop:{record.get('reason', 'unknown')}"] += 1
                else:
                    for field, value in record.items():
                        if field.startswith("n_") and isinstance(value, (int, float)):
                            counts[field] += int(value)
                break
    return totals


@dataclass
class FunnelStage:
    """One stage of a frame accounting funnel (#57)."""
    name: str                                   # "capturer", "encoder", ...
    count: int                                  # frames this stage handled
    losses: List[Tuple[int, str]] = field(default_factory=list)  # (frames, why) on the way to the next stage
    unaccounted: int = 0                        # frames lost on the way to the next stage that no counter explains
    passed: Optional[int] = None                # frames the next stage handled; None for the last stage


@dataclass
class Funnel:
    """Frame accounting for one direction and tile (#57)."""
    sender: str
    receiver: str
    tile: str
    n_tiles: int
    stages: List[FunnelStage]


def frame_accounting(ds: DataStore) -> List[Funnel]:
    """
    Per direction and tile, how many point cloud frames each stage handled and why frames were
    lost between stages (#57). Empty for logs without the per-frame counters of writers and
    readers (VR2Gather before 1.4.7).
    """
    roles = ds.roles()
    directions = [(roles[0], roles[1]), (roles[1], roles[0])] if len(roles) == 2 else []
    funnels: List[Funnel] = []
    for sender, receiver in directions:
        totals = _funnel_totals(ds, sender, receiver)
        tiles = sorted({tile for (part, tile) in totals if part == "pc.writer" and tile is not None}, key=_tile_order)
        if not tiles or not any(totals[("pc.writer", tile)].get("n_packets") for tile in tiles):
            continue
        for tile in tiles:
            stages = []
            for i, (part, name, counter) in enumerate(_FUNNEL_STAGES):
                stage = FunnelStage(name=name, count=_stage_count(totals, part, tile, counter, len(tiles)))
                if i + 1 < len(_FUNNEL_STAGES):
                    next_part, _, next_counter = _FUNNEL_STAGES[i + 1]
                    stage.passed = _stage_count(totals, next_part, tile, next_counter, len(tiles))
                    for loss_part, loss_counter, text in _FUNNEL_LOSSES.get(name, []):
                        lost = _loss_count(totals, loss_part, tile, loss_counter)
                        if lost:
                            stage.losses.append((lost, text))
                    stage.unaccounted = stage.count - stage.passed - sum(n for n, _ in stage.losses)
                stages.append(stage)
            funnels.append(Funnel(sender=sender, receiver=receiver, tile=tile, n_tiles=len(tiles), stages=stages))
    return funnels


def report_frame_accounting(ds: DataStore) -> List[str]:
    """
    Report frame_accounting() as the lines of a text table, for a checker script to print (#57):
    per direction and tile, the frames each stage handled, and between two stages the frames lost
    with their reason, what no counter explains ("unaccounted"), and how many were passed on.
    """
    lines: List[str] = []
    for funnel in frame_accounting(ds):
        lines.append(f"{funnel.sender} → {funnel.receiver}" + (f", tile {funnel.tile}" if funnel.n_tiles > 1 else ""))
        if funnel.n_tiles > 1:
            lines.append("  (capturer and encoder are shared by all tiles)")
        for i, stage in enumerate(funnel.stages):
            lines.append(f"  {stage.name:<12} {stage.count:>6}")
            if stage.passed is None:
                continue
            for lost, text in stage.losses:
                lines.append(f"  {'':<12}   └ {lost:>5} {text}")
            if stage.unaccounted:
                lines.append(f"  {'':<12}   └ {stage.unaccounted:>5} unaccounted")
            lines.append(f"  {'':<12}   → {stage.passed:>5} passed on to the {funnel.stages[i + 1].name}")
        lines.append("")
    if not lines:
        lines.append("no frame accounting: the log has no per-frame counters of writers and readers (VR2Gather before 1.4.7?)")
    return lines


def check_drops(ds: DataStore, max_percent: float) -> List[str]:
    """
    Report stages that dropped more than max_percent of the frames captured, per direction and
    tile, with the reason (#53). Drops are frames lost without anyone choosing to
    (cwi-dis/VR2Gather#457); skips and unused frames don't count.
    """
    problems = []
    for funnel in frame_accounting(ds):
        captured = funnel.stages[0].count
        if not captured:
            continue
        where = f"{funnel.sender} → {funnel.receiver}" + (f", tile {funnel.tile}" if funnel.n_tiles > 1 else "")
        for stage in funnel.stages:
            for lost, text in stage.losses:
                if not text.startswith(("dropped", "refused")):
                    continue  # Skips, unused frames and network or connector losses are not drops
                percent = 100 * lost / captured
                if percent > max_percent:
                    problems.append(f"{where}: {stage.name}: {lost} of {captured} captured frames {text} ({percent:.1f}%)")
    return problems


def check_unaccounted(ds: DataStore, max_percent: float, *, skip: Sequence[str] = ()) -> List[str]:
    """
    Report frames that no counter explains, between two stages, above max_percent of the frames
    captured (#57). skip names stages ("transmitter", ...) whose unaccounted frames are expected,
    such as WebRTC's frames sent before the receiving side was connected.
    """
    problems = []
    for funnel in frame_accounting(ds):
        captured = funnel.stages[0].count
        if not captured:
            continue
        where = f"{funnel.sender} → {funnel.receiver}" + (f", tile {funnel.tile}" if funnel.n_tiles > 1 else "")
        for i, stage in enumerate(funnel.stages):
            if stage.name in skip or stage.passed is None:
                continue
            if 100 * stage.unaccounted / captured > max_percent:
                problems.append(f"{where}: {stage.unaccounted} frames between {stage.name} and {funnel.stages[i + 1].name} unaccounted "
                                f"({100 * stage.unaccounted / captured:.1f}% of {captured} captured)")
    return problems


def _tile_order(tile: str) -> Tuple[int, str]:
    return (int(tile), tile) if tile.lstrip("-").isdigit() else (1 << 30, tile)


def _stage_count(totals: Dict[Tuple[str, Optional[str]], Dict[str, int]], part: str, tile: str, counter: str, n_tiles: int) -> int:
    """Frames a stage handled for one tile. The encoder counts every tile's output, so its count is divided."""
    if part in _SHARED_STAGES:
        count = sum(counts.get(counter, 0) for (p, _), counts in totals.items() if p == part)
        return count // n_tiles if part == "pc.encoder" else count
    return totals.get((part, tile), {}).get(counter, 0)


def _loss_count(totals: Dict[Tuple[str, Optional[str]], Dict[str, int]], part: str, tile: str, counter: str) -> int:
    """Frames lost at one stage for one tile; encoder drops are per output stream, capturer drops shared."""
    if part == "pc.grabber":
        return sum(counts.get(counter, 0) for (p, _), counts in totals.items() if p == part)
    return totals.get((part, tile), {}).get(counter, 0)


# The previous scene's pipelines (such as the login scene's self view) keep running for about a
# second after the next scene starts, and count their frames as unused (seen in
# cwi-dis/2024-spirit-lldash test runs of 2026-12-01). Unused frames that early aren't a problem.
UNUSED_GRACE_S = 3.0


def check_unused(ds: DataStore, *, grace_s: float = UNUSED_GRACE_S, ignore_components: Sequence[str] = ("AsyncWebRTCWriter",)) -> List[str]:
    """
    Report components that count unused frames (n_unused, n_unused_self) during a scene, after
    its first grace_s seconds (#53). Unused frames are frames nobody needs
    (cwi-dis/VR2Gather#457): normal in the login scene, but during a session they mean a pipeline
    was set up without a consumer. ignore_components lists components whose unused frames are
    normal: by default the WebRTC writer, which counts frames from before its peer was ready
    (cwi-dis/VR2Gather#463).
    """
    totals: Dict[Tuple[str, str], int] = defaultdict(int)
    for role in ds.roles():
        windows = [(row.t_start + grace_s, row.t_end if row.t_end == row.t_end else float("inf"))
                   for row in ds.scenes(role).itertuples()]
        for record in ds.data:
            if record.get("role") != role:
                continue
            component = _component_type(record)
            if any(component.startswith(ignored) for ignored in ignore_components):
                continue
            unused = sum(record.get(f, 0) for f in ("n_unused", "n_unused_self") if isinstance(record.get(f), (int, float)))
            t = record.get("sessiontime")
            if unused and t is not None and any(start <= t <= end for start, end in windows):
                totals[(role, component)] += int(unused)
    return [f"{role}: {component}: {n} unused frames during the session (no consumer?)" for (role, component), n in totals.items()]


def check_unity_logs(ds: DataStore, patterns: Sequence[str], *, ignore: Sequence[str] = (), max_lines: int = 5) -> List[str]:
    """
    Report lines of each role's unity.log (collected by VRTrun into <run>/<role>/unity.log) that
    contain one of patterns and none of ignore. At most max_lines per role are quoted, followed
    by a count of the rest. A missing unity.log is reported as well.

    For example patterns=["Revert to avatar"] finds a point cloud user that fell back to an
    avatar, which doesn't show in stats.log (cwi-dis/VR2Gather#450).
    """
    if not ds.filename or ds.filename == "-":
        return ["can't check unity.log: this DataStore wasn't loaded from a file"]
    run_dir = os.path.dirname(os.path.abspath(ds.filename))
    problems = []
    for role in ds.roles():
        path = os.path.join(run_dir, role, "unity.log")
        if not os.path.exists(path):
            problems.append(f"{role}: no unity.log ({path})")
            continue
        found = []
        with open(path, encoding="utf-8", errors="replace") as f:
            for number, line in enumerate(f, 1):
                if any(p in line for p in patterns) and not any(i in line for i in ignore):
                    found.append(f"{role}: unity.log line {number}: {line.strip()[:200]}")
        problems += found[:max_lines]
        if len(found) > max_lines:
            problems.append(f"{role}: … and {len(found) - max_lines} more such lines in unity.log")
    return problems
