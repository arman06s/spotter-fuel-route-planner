import logging
import os
import sys

from django.apps import AppConfig

logger = logging.getLogger(__name__)


class FuelRouteConfig(AppConfig):
    name = "fuelroute"
    verbose_name = "Fuel route planner"

    def ready(self):
        # Warm the station index and city lookup once per process so the first
        # request is as fast as the rest. Skipped for management commands
        # other than the server, and in tests (which use their own fixtures).
        if os.environ.get("FR_SKIP_WARMUP") == "1" or "test" in sys.argv:
            return
        if len(sys.argv) > 1 and sys.argv[1] not in ("runserver",) and "gunicorn" not in sys.argv[0]:
            return
        from .services.geocoding import city_centroids
        from .services.stations import get_station_index

        try:
            get_station_index()
            city_centroids()
        except FileNotFoundError:
            logger.warning("stations_geocoded.csv missing; run `python manage.py geocode_stations`.")
