"""Near-duplicate detection with perceptual hashes (needs the optional imagehash)."""

from __future__ import annotations

from pathlib import Path
from typing import Callable


class DedupUnavailableError(ImportError):
    """Raised when the optional perceptual-hash dependency is unavailable."""


def find_duplicates(
    files: list[Path],
    load: Callable[[Path], object],
    threshold: int = 8,
    cancel_check: Callable[[], bool] | None = None,
    progress: Callable[[int, int], None] | None = None,
) -> list[tuple[Path, Path, int]]:
    """Find near-duplicate image pairs.

    ``load(path)`` returns an RGB picture to hash; a file it can't load is
    left out. Returns (file_a, file_b, hamming_distance) for every pair at or
    below ``threshold``. A cancelled scan returns an empty list.
    """
    try:
        import imagehash
    except ImportError as exc:
        raise DedupUnavailableError(
            "imagehash is not installed; pip install imagehash to enable dedup"
        ) from exc

    total_work = max(1, len(files) + len(files) * max(0, len(files) - 1) // 2)
    work_done = 0

    def report(force: bool = False):
        if progress is not None and (force or work_done == 1 or work_done % 16 == 0):
            progress(work_done, total_work)

    hashes: list[tuple[Path, object]] = []
    for f in files:
        if cancel_check is not None and cancel_check():
            return []
        try:
            hashes.append((f, imagehash.average_hash(load(f))))
        except Exception:
            continue
        work_done += 1
        report()

    dupes: list[tuple[Path, Path, int]] = []
    for i, (fa, ha) in enumerate(hashes):
        for fb, hb in hashes[i + 1:]:
            if cancel_check is not None and cancel_check():
                return []
            dist = ha - hb
            if dist <= threshold:
                dupes.append((fa, fb, dist))
            work_done += 1
            report()
    if progress is not None:
        work_done = total_work
        report(force=True)
    return dupes


def group_duplicates(dupes: list[tuple[Path, Path, int]]) -> list[list[Path]]:
    """Build connected-component groups from pairwise duplicates."""
    parent: dict[Path, Path] = {}

    def find(x: Path) -> Path:
        while parent.get(x, x) != x:
            parent[x] = parent.get(parent[x], parent[x])
            x = parent[x]
        return x

    def union(a: Path, b: Path):
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[ra] = rb

    for fa, fb, _ in dupes:
        parent.setdefault(fa, fa)
        parent.setdefault(fb, fb)
        union(fa, fb)

    groups: dict[Path, list[Path]] = {}
    for p in parent:
        root = find(p)
        groups.setdefault(root, []).append(p)
    return [g for g in groups.values() if len(g) > 1]
