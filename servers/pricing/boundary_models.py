"""Boundaries fetched from OpenStreetMap or the US Census, kept so each place is fetched once (round 18)."""

from django.db import models
from django.utils import timezone


class BoundaryCache(models.Model):
    #: "tiger:1682810" (Census GEOID) or "osm:R7868535" (OpenStreetMap type + id).
    ref = models.CharField(max_length=40, unique=True)
    name = models.CharField(max_length=160)
    source = models.CharField(max_length=8)
    credit = models.CharField(max_length=80)
    #: GeoJSON Polygon / MultiPolygon, or null when the source has only a point (offer a circle).
    geometry = models.JSONField(null=True, blank=True)
    centre_lat = models.FloatField()
    centre_lng = models.FloatField()
    #: OSM category/type of a special place, e.g. ["aeroway", "aerodrome"].
    category = models.JSONField(default=list, blank=True)
    fetched_at = models.DateTimeField(default=timezone.now)

    class Meta:
        app_label = 'pricing'
        ordering = ['ref']

    def as_dict(self):
        return {'ref': self.ref, 'name': self.name, 'source': self.source, 'credit': self.credit,
                'geometry': self.geometry, 'centre': {'lat': self.centre_lat, 'lng': self.centre_lng}}
