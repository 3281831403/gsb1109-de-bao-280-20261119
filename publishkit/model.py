"""Source data model for the local publish workbench."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class SourceRing:
    """One source ring.

    ``ring_id`` is the stable provenance identity (e.g. ``coast:lake-small``).
    Points are canonical map-plane coordinates with Y pointing north; the
    closing vertex is not repeated.  ``role`` is ``"exterior"`` or ``"hole"``.
    """

    ring_id: str
    points: tuple[tuple[float, float], ...]
    role: str = "exterior"

    def closed(self) -> list[tuple[float, float]]:
        pts = list(self.points)
        if pts and pts[0] != pts[-1]:
            pts.append(pts[0])
        return pts


@dataclass
class SourceFeature:
    source_id: str
    kind: str
    rings: list[SourceRing] = field(default_factory=list)
    properties: dict[str, Any] = field(default_factory=dict)
    geom_type: str = "Polygon"

    @property
    def exterior(self) -> SourceRing | None:
        for ring in self.rings:
            if ring.role == "exterior":
                return ring
        return self.rings[0] if self.rings else None

    @property
    def holes(self) -> list[SourceRing]:
        return [ring for ring in self.rings if ring.role == "hole"]


@dataclass
class SourceDataset:
    name: str
    bounds: tuple[float, float, float, float]
    features: list[SourceFeature]

    def by_id(self, source_id: str) -> SourceFeature | None:
        for feature in self.features:
            if feature.source_id == source_id:
                return feature
        return None

    def geojson(self) -> dict[str, Any]:
        """Serialise the dataset as a GeoJSON FeatureCollection."""
        geojson_features = []
        for feature in self.features:
            coordinates = []
            for ring in feature.rings:
                coordinates.append([list(p) for p in ring.closed()])
            geojson_features.append(
                {
                    "type": "Feature",
                    "id": feature.source_id,
                    "properties": {"source_id": feature.source_id, "kind": feature.kind, **feature.properties},
                    "geometry": {"type": "Polygon", "coordinates": coordinates},
                }
            )
        return {
            "type": "FeatureCollection",
            "name": self.name,
            "bounds": list(self.bounds),
            "features": geojson_features,
        }
