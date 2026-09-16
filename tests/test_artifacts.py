from __future__ import annotations

import json
import struct
import zlib

from test_cli import run_cli

from matlab_figure_ci.artifacts import inspect_artifacts


def _png(width: int, height: int, pixels_per_meter: int | None = None) -> bytes:
    chunks = [
        (b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0)),
    ]
    if pixels_per_meter is not None:
        chunks.append((b"pHYs", struct.pack(">IIB", pixels_per_meter, pixels_per_meter, 1)))
    chunks.append((b"IEND", b""))
    payload = bytearray(b"\x89PNG\r\n\x1a\n")
    for kind, data in chunks:
        payload.extend(struct.pack(">I", len(data)))
        payload.extend(kind)
        payload.extend(data)
        payload.extend(struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF))
    return bytes(payload)


def test_inspect_png_reports_dimensions_and_dpi(tmp_path):
    image = tmp_path / "figure.png"
    image.write_bytes(_png(1800, 1200, 11811))

    result = inspect_artifacts(tmp_path, ["figure.png"])

    assert result.error_count == 0
    assert result.warning_count == 0
    assert result.items[0].status == "ok"
    assert result.items[0].details["format"] == "png"
    assert result.items[0].details["width"] == 1800
    assert result.items[0].details["height"] == 1200
    assert result.items[0].details["dpi_x"] == 300.0
    assert result.items[0].details["dpi_y"] == 300.0


def test_inspect_png_enforces_requested_dimensions_and_dpi(tmp_path):
    image = tmp_path / "small.png"
    image.write_bytes(_png(640, 480))

    result = inspect_artifacts(
        tmp_path,
        ["small.png"],
        min_width=1200,
        min_height=800,
        min_dpi=300,
    )

    assert result.error_count == 3
    assert result.exit_code == 1
    assert {finding.rule_id for finding in result.items[0].findings} == {
        "artifact.width",
        "artifact.height",
        "artifact.dpi_missing",
    }


def test_inspect_png_rejects_corrupt_chunk_crc(tmp_path):
    image = tmp_path / "corrupt.png"
    data = bytearray(_png(1800, 1200))
    data[29] ^= 0xFF
    image.write_bytes(data)

    result = inspect_artifacts(tmp_path, ["corrupt.png"])

    assert result.error_count == 1
    assert result.items[0].findings[0].rule_id == "artifact.png_crc"


def test_inspect_svg_rejects_scripts_and_external_references(tmp_path):
    svg = tmp_path / "unsafe.svg"
    svg.write_text(
        """<svg xmlns="http://www.w3.org/2000/svg" width="640" height="480">
        <script>alert('x')</script>
        <image href="https://example.com/private.png" />
        </svg>""",
        encoding="utf-8",
    )

    result = inspect_artifacts(tmp_path, ["unsafe.svg"])

    assert result.error_count == 2
    assert {finding.rule_id for finding in result.items[0].findings} == {
        "artifact.svg_script",
        "artifact.svg_external_reference",
    }


def test_svg_is_not_subject_to_raster_pixel_thresholds(tmp_path):
    svg = tmp_path / "vector.svg"
    svg.write_text(
        '<svg xmlns="http://www.w3.org/2000/svg" width="128.058mm" height="76.5528mm" '
        'viewBox="0 0 363 217"><path d="M0 0L363 217" /></svg>',
        encoding="utf-8",
    )

    result = inspect_artifacts(
        tmp_path,
        ["vector.svg"],
        min_width=1200,
        min_height=800,
        min_dpi=300,
    )

    assert result.error_count == 0
    assert result.items[0].status == "ok"


def test_inspect_rejects_paths_outside_repository(tmp_path):
    outside = tmp_path.parent / "outside.png"
    outside.write_bytes(_png(10, 10))

    result = inspect_artifacts(tmp_path, ["../outside.png"])

    assert result.error_count == 1
    assert result.items[0].path == "<outside-repository>"
    assert result.items[0].findings[0].rule_id == "artifact.path_outside_repository"


def test_artifact_cli_writes_machine_readable_json(tmp_path):
    (tmp_path / "figure.png").write_bytes(_png(1800, 1200, 11811))

    result = run_cli(
        ["artifact", "figure.png", "--format", "json", "--min-width", "1200", "--min-dpi", "300"],
        tmp_path,
    )

    payload = json.loads(result.stdout)
    assert result.returncode == 0
    assert payload["schema_version"] == 1
    assert payload["summary"] == {"errors": 0, "warnings": 0, "files": 1}
    assert payload["items"][0]["details"]["width"] == 1800
