"""Attach coordinates to the fuel price file, offline.

The source file has city and state but no coordinates. Each US station gets
the centroid of its city from the bundled US ZIP code data (the `zipcodes`
package), so no geocoding API is needed. Canadian rows are left out because
routes are US-only. Run once after the price file changes:

    python manage.py geocode_stations
"""
import csv
from pathlib import Path

from django.conf import settings
from django.core.management.base import BaseCommand

from fuelroute.services.geocoding import STATE_CODES, city_centroids, normalize_city


class Command(BaseCommand):
    help = "Build stations_geocoded.csv from the raw fuel price CSV."

    def add_arguments(self, parser):
        cfg = settings.FUEL_ROUTE
        parser.add_argument("--input", default=str(cfg["RAW_PRICES_CSV"]))
        parser.add_argument("--output", default=str(cfg["STATIONS_CSV"]))

    def handle(self, *args, input, output, **opts):
        centroids = city_centroids()
        rows_in = matched = skipped_non_us = 0
        unmatched: list[str] = []
        out_rows = []
        with open(input, newline="", encoding="utf-8-sig") as fh:
            for row in csv.DictReader(fh):
                rows_in += 1
                state = row["State"].strip().upper()
                if state not in STATE_CODES:
                    skipped_non_us += 1
                    continue
                city = row["City"].strip()
                pt = centroids.get((normalize_city(city), state))
                if pt is None:
                    unmatched.append(f"{city}, {state}")
                    continue
                matched += 1
                out_rows.append({
                    "opis_id": row["OPIS Truckstop ID"].strip(),
                    "name": row["Truckstop Name"].strip(),
                    "address": row["Address"].strip(),
                    "city": city,
                    "state": state,
                    "price": row["Retail Price"].strip(),
                    "lat": f"{pt[0]:.6f}",
                    "lng": f"{pt[1]:.6f}",
                })
        Path(output).parent.mkdir(parents=True, exist_ok=True)
        with open(output, "w", newline="", encoding="utf-8") as fh:
            w = csv.DictWriter(fh, fieldnames=list(out_rows[0].keys()) if out_rows else ["opis_id"])
            w.writeheader()
            w.writerows(out_rows)
        self.stdout.write(self.style.SUCCESS(
            f"{rows_in} rows read, {matched} US stations geocoded, {skipped_non_us} non-US skipped, "
            f"{len(unmatched)} unmatched -> {output}"
        ))
        for name in sorted(set(unmatched))[:20]:
            self.stdout.write(f"  unmatched: {name}")
