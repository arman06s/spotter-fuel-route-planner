"""Django settings for the fuel route planner.

The service is stateless: fuel stations are loaded once per process into an
in-memory spatial index, and route results are cached. No database is needed.
"""
import os
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent

SECRET_KEY = os.environ.get("DJANGO_SECRET_KEY", "dev-only-insecure-key-change-me")
DEBUG = os.environ.get("DJANGO_DEBUG", "1") == "1"
ALLOWED_HOSTS = [h for h in os.environ.get("DJANGO_ALLOWED_HOSTS", "*").split(",") if h]
# Render and similar hosts terminate TLS at a proxy.
SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
if not DEBUG and SECRET_KEY.startswith("dev-only"):
    raise RuntimeError("Set DJANGO_SECRET_KEY when DJANGO_DEBUG=0.")

INSTALLED_APPS = [
    "django.contrib.staticfiles",
    "fuelroute.apps.FuelRouteConfig",
]

MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.gzip.GZipMiddleware",
]

ROOT_URLCONF = "config.urls"
WSGI_APPLICATION = "config.wsgi.application"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [],
        "APP_DIRS": True,
        "OPTIONS": {"context_processors": ["django.template.context_processors.request"]},
    }
]

DATABASES: dict = {}

# A file cache on local disk is shared by every gunicorn worker on the machine,
# so a repeat request finds the route whichever worker answers it. (An
# in-memory cache is per process: with two workers, the second worker's first
# request would call the routing API again.) Across machines, use Redis.
CACHES = {
    "default": {
        "BACKEND": "django.core.cache.backends.filebased.FileBasedCache",
        "LOCATION": os.environ.get("FUEL_ROUTE_CACHE_DIR", "/tmp/fuel-route-cache"),
        "TIMEOUT": 60 * 60 * 24,
        "OPTIONS": {"MAX_ENTRIES": 5000},
    }
}

LANGUAGE_CODE = "en-us"
TIME_ZONE = "UTC"
USE_TZ = True
STATIC_URL = "static/"
DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

# --- Fuel route planner -----------------------------------------------------
FUEL_ROUTE = {
    # Vehicle assumptions from the brief.
    "MAX_RANGE_MILES": float(os.environ.get("FR_MAX_RANGE_MILES", 500)),
    "MPG": float(os.environ.get("FR_MPG", 10)),
    # Fuel the truck must still have on arrival.
    "RESERVE_MILES": float(os.environ.get("FR_RESERVE_MILES", 50)),
    # How full the tank is at departure, in percent. Trucks normally leave the
    # yard full; the trip cost is the fuel bought on the way.
    "START_FUEL_PCT": float(os.environ.get("FR_START_FUEL_PCT", 100)),
    # Fixed cost charged per fuel stop when choosing stops (driver time,
    # detour). It removes "stop for half a gallon to save a cent" top-ups.
    # It shapes the plan only; reported totals are fuel cost alone. 0 = pure
    # cheapest-fuel plan.
    "STOP_COST_USD": float(os.environ.get("FR_STOP_COST_USD", 10)),
    # How far off the route line a station may be and still count as "on route".
    # Station coordinates are town-level, so this absorbs that imprecision.
    "CORRIDOR_MILES": float(os.environ.get("FR_CORRIDOR_MILES", 10)),
    # Free routing backend (OSRM demo server, no key). One call per new route.
    "OSRM_BASE_URL": os.environ.get("FR_OSRM_BASE_URL", "https://router.project-osrm.org"),
    "HTTP_TIMEOUT_SECONDS": float(os.environ.get("FR_HTTP_TIMEOUT", 20)),
    # Free-text places that are not "City, ST", ZIP or "lat,lng" fall back to
    # Nominatim (OpenStreetMap). Turn off to guarantee a single external call.
    "ENABLE_NOMINATIM_FALLBACK": os.environ.get("FR_NOMINATIM_FALLBACK", "1") == "1",
    "NOMINATIM_URL": os.environ.get("FR_NOMINATIM_URL", "https://nominatim.openstreetmap.org/search"),
    "USER_AGENT": "fuel-route-planner/1.0",
    "STATIONS_CSV": BASE_DIR / "fuelroute" / "data" / "stations_geocoded.csv",
    "RAW_PRICES_CSV": BASE_DIR / "fuelroute" / "data" / "fuel_prices.csv",
    "ROUTE_CACHE_SECONDS": 60 * 60 * 24,
}

LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "handlers": {"console": {"class": "logging.StreamHandler"}},
    "loggers": {"fuelroute": {"handlers": ["console"], "level": os.environ.get("FR_LOG_LEVEL", "INFO")}},
}
