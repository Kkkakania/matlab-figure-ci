"""Inspect rendered PNG and SVG figure artifacts without optional dependencies."""

from __future__ import annotations

import re
import struct
import xml.etree.ElementTree as ET
import zlib
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
SVG_HREF_KEYS = {"href", "{http://www.w3.org/1999/xlink}href"}


@dataclass
class ArtifactFinding:
    severity: str
    rule_id: str
    message: str

    def to_dict(self) -> dict[str, str]:
        return {"severity": self.severity, "rule_id": self.rule_id, "message": self.message}


@dataclass
class ArtifactItem:
    status: str
    path: str
    details: dict[str, Any] = field(default_factory=dict)
    findings: list[ArtifactFinding] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "path": self.path,
            "details": self.details,
            "findings": [finding.to_dict() for finding in self.findings],
        }


@dataclass
class ArtifactResults:
    items: list[ArtifactItem] = field(default_factory=list)

    @property
    def error_count(self) -> int:
        return sum(
            1
            for item in self.items
            for finding in item.findings
            if finding.severity == "error"
        )

    @property
    def warning_count(self) -> int:
        return sum(
            1
            for item in self.items
            for finding in item.findings
            if finding.severity == "warning"
        )

    @property
    def exit_code(self) -> int:
        return 1 if self.error_count else 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": 1,
            "summary": {
                "errors": self.error_count,
                "warnings": self.warning_count,
                "files": len(self.items),
            },
            "items": [item.to_dict() for item in self.items],
        }


def _finding(rule_id: str, message: str, severity: str = "error") -> ArtifactFinding:
    return ArtifactFinding(severity, rule_id, message)


def _png_details(path: Path) -> tuple[dict[str, Any], list[ArtifactFinding]]:
    data = path.read_bytes()
    if not data.startswith(PNG_SIGNATURE):
        return {}, [_finding("artifact.png_invalid", "invalid PNG signature")]

    offset = len(PNG_SIGNATURE)
    details: dict[str, Any] = {"format": "png"}
    findings: list[ArtifactFinding] = []
    saw_ihdr = False
    saw_iend = False

    while offset + 12 <= len(data):
        length = struct.unpack(">I", data[offset : offset + 4])[0]
        chunk_type = data[offset + 4 : offset + 8]
        chunk_end = offset + 12 + length
        if chunk_end > len(data):
            findings.append(_finding("artifact.png_truncated", "truncated PNG chunk"))
            break
        chunk = data[offset + 8 : offset + 8 + length]
        stored_crc = struct.unpack(">I", data[offset + 8 + length : chunk_end])[0]
        expected_crc = zlib.crc32(chunk_type + chunk) & 0xFFFFFFFF
        if stored_crc != expected_crc:
            chunk_label = chunk_type.decode("ascii", errors="replace")
            findings.append(_finding("artifact.png_crc", f"PNG chunk {chunk_label} has an invalid CRC"))
        if chunk_type == b"IHDR":
            if length != 13:
                findings.append(_finding("artifact.png_invalid", "invalid PNG IHDR length"))
                break
            width, height, bit_depth, color_type, _, _, _ = struct.unpack(">IIBBBBB", chunk)
            details.update(
                {
                    "width": width,
                    "height": height,
                    "bit_depth": bit_depth,
                    "color_type": color_type,
                }
            )
            saw_ihdr = True
        elif chunk_type == b"pHYs" and length == 9:
            pixels_x, pixels_y, unit = struct.unpack(">IIB", chunk)
            if unit == 1:
                details["dpi_x"] = round(pixels_x * 0.0254, 1)
                details["dpi_y"] = round(pixels_y * 0.0254, 1)
        if chunk_type == b"IEND":
            saw_iend = True
            break
        offset = chunk_end

    if not saw_ihdr:
        findings.append(_finding("artifact.png_invalid", "PNG is missing an IHDR chunk"))
    if not saw_iend:
        findings.append(_finding("artifact.png_invalid", "PNG is missing an IEND chunk"))
    return details, findings


def _svg_number(value: str | None) -> float | None:
    if not value:
        return None
    match = re.fullmatch(r"\s*([0-9]+(?:\.[0-9]+)?)\s*(?:px|pt|pc|mm|cm|in)?\s*", value)
    return float(match.group(1)) if match else None


def _local_name(tag: str) -> str:
    return tag.rsplit("}", 1)[-1].lower()


def _svg_details(path: Path) -> tuple[dict[str, Any], list[ArtifactFinding]]:
    try:
        root = ET.parse(path).getroot()
    except (ET.ParseError, OSError) as exc:
        return {}, [_finding("artifact.svg_invalid", f"invalid SVG XML: {exc}")]

    if _local_name(root.tag) != "svg":
        return {}, [_finding("artifact.svg_invalid", "root element is not svg")]

    width = _svg_number(root.attrib.get("width"))
    height = _svg_number(root.attrib.get("height"))
    view_box = root.attrib.get("viewBox")
    if (width is None or height is None) and view_box:
        parts = view_box.replace(",", " ").split()
        if len(parts) == 4:
            try:
                width = width if width is not None else float(parts[2])
                height = height if height is not None else float(parts[3])
            except ValueError:
                pass

    details: dict[str, Any] = {"format": "svg"}
    if width is not None:
        details["width"] = width
    if height is not None:
        details["height"] = height
    if view_box:
        details["view_box"] = view_box

    findings: list[ArtifactFinding] = []
    scripts = 0
    external_references: list[str] = []
    for element in root.iter():
        if _local_name(element.tag) == "script":
            scripts += 1
        for key, value in element.attrib.items():
            if key in SVG_HREF_KEYS and value and not value.startswith(("#", "data:")):
                external_references.append(value)

    details["script_count"] = scripts
    details["external_reference_count"] = len(external_references)
    if scripts:
        findings.append(_finding("artifact.svg_script", f"SVG contains {scripts} script element(s)"))
    if external_references:
        findings.append(
            _finding(
                "artifact.svg_external_reference",
                f"SVG contains {len(external_references)} external resource reference(s)",
            )
        )
    return details, findings


def _apply_thresholds(
    details: dict[str, Any],
    findings: list[ArtifactFinding],
    *,
    min_width: int,
    min_height: int,
    min_dpi: float | None,
) -> None:
    if details.get("format") != "png":
        return
    width = details.get("width")
    height = details.get("height")
    if min_width and (width is None or width < min_width):
        message = "figure width is unavailable" if width is None else f"figure width {width:g} is below {min_width}"
        findings.append(_finding("artifact.width", message))
    if min_height and (height is None or height < min_height):
        message = "figure height is unavailable" if height is None else f"figure height {height:g} is below {min_height}"
        findings.append(_finding("artifact.height", message))
    if min_dpi is not None:
        dpi_x = details.get("dpi_x")
        dpi_y = details.get("dpi_y")
        if dpi_x is None or dpi_y is None:
            findings.append(_finding("artifact.dpi_missing", "PNG has no physical-resolution metadata"))
        elif min(dpi_x, dpi_y) < min_dpi:
            findings.append(
                _finding("artifact.dpi", f"PNG resolution {min(dpi_x, dpi_y):g} DPI is below {min_dpi:g}")
            )


def inspect_artifacts(
    root: Path,
    paths: Iterable[str],
    *,
    min_width: int = 0,
    min_height: int = 0,
    min_dpi: float | None = None,
) -> ArtifactResults:
    root = root.resolve()
    result = ArtifactResults()
    for value in paths:
        candidate = root / value
        try:
            path = candidate.resolve()
            rel = path.relative_to(root).as_posix()
        except (OSError, ValueError):
            result.items.append(
                ArtifactItem(
                    "error",
                    "<outside-repository>",
                    findings=[_finding("artifact.path_outside_repository", "artifact path is outside the repository")],
                )
            )
            continue

        if not path.is_file():
            result.items.append(
                ArtifactItem("error", rel, findings=[_finding("artifact.missing", "artifact file does not exist")])
            )
            continue

        if path.suffix.lower() == ".png":
            details, findings = _png_details(path)
        elif path.suffix.lower() == ".svg":
            details, findings = _svg_details(path)
        else:
            details = {"format": path.suffix.lower().lstrip(".") or "unknown"}
            findings = [
                _finding(
                    "artifact.unsupported_format",
                    "only PNG and SVG artifacts are currently inspected",
                    severity="warning",
                )
            ]

        _apply_thresholds(
            details,
            findings,
            min_width=min_width,
            min_height=min_height,
            min_dpi=min_dpi,
        )
        status = "error" if any(item.severity == "error" for item in findings) else "warning" if findings else "ok"
        result.items.append(ArtifactItem(status, rel, details, findings))
    return result
