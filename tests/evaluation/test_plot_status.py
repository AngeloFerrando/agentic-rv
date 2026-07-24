from __future__ import annotations

from pathlib import Path

from evaluation.benchmarks.reporting import _generate_plots


def test_plot_regeneration_removes_stale_status_and_images(tmp_path: Path) -> None:
    plot_directory = tmp_path / "plots"
    plot_directory.mkdir()
    stale_image = plot_directory / "old.png"
    stale_image.write_bytes(b"not really an image")
    stale_status = plot_directory / "SKIPPED.txt"
    stale_status.write_text("old status", encoding="utf-8")

    files, status = _generate_plots(plot_directory, [])

    assert not stale_image.exists()
    if status == "generated":
        assert files == []
        assert not stale_status.exists()
    else:
        assert status.startswith("skipped:")
        assert stale_status.exists()
