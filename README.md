# Fuel route planner (Django)

An API that takes a start and finish in the USA and returns the driving route,
the cheapest set of fuel stops along it, and the total fuel cost.

Vehicle assumptions from the brief: 500-mile range, 10 miles per gallon. Fuel
prices come from the provided `fuel-prices-for-be-assessment.csv`.

**Live:** https://fuel-route-planner-xn55.onrender.com/ (map) and
[`/api/route?start=Chicago, IL&finish=Denver, CO`](https://fuel-route-planner-xn55.onrender.com/api/route?start=Chicago,%20IL&finish=Denver,%20CO) (API).
It runs on Render's free plan, which sleeps after 15 minutes without traffic,
so the first request after a pause can take about a minute.

## Quick start

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
python manage.py geocode_stations   # one-off: adds coordinates to the price file (offline)
python manage.py runserver
```

Then open `http://127.0.0.1:8000/` for a map, or call the API:

```bash
curl "http://127.0.0.1:8000/api/route?start=Chicago,%20IL&finish=Denver,%20CO"
```

Run the tests (fully offline, routing is mocked):

```bash
python manage.py test fuelroute
```

Django 6.1.4, Python 3.12+. No database: the station list is loaded into
memory once per process.

## API

### `GET /api/route` (or `POST` with a JSON body)

| Parameter | Required | Default | Meaning |
|---|---|---|---|
| `start` | yes | | `City, ST`, `City, State`, a 5-digit ZIP, or `lat,lng` |
| `finish` | yes | | same |
| `stop_cost` | no | `10` | dollars charged per stop when choosing stops (see below); `0` = cheapest fuel only |
| `start_fuel_pct` | no | `100` | how full the tank is at departure; trucks normally leave the yard full |
| `reserve_miles` | no | `50` | fuel the truck must still have on arrival |
| `corridor_miles` | no | `10` | how far from the route a station may be |
| `mpg` | no | `10` | fuel economy (brief: 10) |
| `max_range_miles` | no | `500` | range on a full tank (brief: 500) |
| `include_corridor` | no | off | `1` adds `corridor_stations`: every station the optimizer considered, for a price layer |
| `via` | no | | up to 8 stops in between, in order, separated by `\|` (or a JSON list); the route passes through each and `route.leg_miles` gives each leg |

`start` and `finish` also accept a bare city (`Chicago` resolves to the largest
US city of that name) and `City ST` without a comma, all resolved locally.

`total_fuel_cost` is the diesel bought on the way. The summary also gives
`starting_fuel_gallons`, `fuel_burned_gallons`, `arrival_fuel_gallons` and
`fuel_cost_per_mile`. The response also carries `summary.savings_vs_corridor_average`,
`summary.estimated_co2_kg` (EPA 10.18 kg CO2 per gallon of diesel),
`rest_stops` (see step 5 below), `arrival_after_hours` on every stop, and an
`hours_of_service` summary with the door-to-door trip time.

### `POST /api/dispatch` and `GET /fleet`: fleet dispatch

A fleet's biggest hidden cost is empty ("deadhead") miles: driving to a pickup
or back home with nothing on board. US fleets typically run 15 to 35% of their
miles empty. Given the trucks and the loads waiting, this endpoint builds a run
for each truck: a chain of loads, each picked up near where the last one was
dropped, ending back at the truck's home base, with a fuel plan for the whole
road route.

```json
{"trucks": [{"id": "T1", "at": "Macon, GA", "home": "Atlanta, GA"}, {"id": "T2", "at": "Nashville, TN", "home": "Nashville, TN"}],
 "loads":  [{"id": "L2", "pickup": "Nashville, TN", "dropoff": "Birmingham, AL"},
            {"id": "L5", "pickup": "Birmingham, AL", "dropoff": "Atlanta, GA"}],
 "max_empty_miles": 400, "max_days": 4, "max_loads_per_truck": 4}
```

* `at` is where the truck is, or where it will be free. `home` is optional;
  when given, the run ends there and the drive home counts as empty miles, so
  a load heading toward home (a backhaul) is preferred.
* The limits are the ones dispatchers work to: `max_empty_miles` (farthest a
  truck drives empty to one pickup), `max_days` (driver back home within, using
  50 mph, 2 hours at each pickup and drop-off and US hours-of-service rest) and
  `max_loads_per_truck`.
* This is a small vehicle-routing problem with pickups and deliveries. It is
  solved with regret insertion (place first the load that loses most by
  waiting), then local search that moves and swaps loads between runs until
  nothing improves. It finds the same plans as an exact solver on small boards
  and runs in about 2 seconds for 25 trucks and 40 loads. The response compares
  it with two baselines: each load to the nearest truck in the order it came in,
  and the best one-load-per-truck plan (Hungarian method). It is never worse
  than either.
* Distances for planning come from one OSRM table call; if that fails,
  straight-line miles × 1.2 are used and the response says so. Then each run is
  routed on real roads through all its stops (one routing call per truck, up to
  12) and gets its own fuel plan: cheapest stations on that road, gallons,
  cost and rest breaks. Set `"plan_fuel": false` to skip this step.

`/fleet` is the same thing on a map: each truck's run in its own colour,
loaded legs solid and empty legs dashed along the real roads, fuel stops as
diamonds, and the trucks driving their runs.

### `GET /api/places?q=chi`

Search-box suggestions from local ZIP code data, no external calls: city
prefixes ranked by size, ZIP prefixes, or a `lat,lng` pair.

### `GET /` and `GET /api/route/map?start=…&finish=…`

The planner UI: search with suggestions, popular freight lanes, pick points on
the map, truck settings, animated route, corridor price layer, fuel-in-tank
chart, stop timeline with fuel and rest stops, a departure time that turns
every stop into a clock time, trip replay, share link and JSON download. A link with
`start` and `finish` renders the plan on the server, so it can be shared.

Response (trimmed; numbers are illustrative):

```json
{
  "start":  {"query": "Chicago, IL", "label": "Chicago, IL", "lat": 41.84, "lng": -87.68, "resolved_by": "city"},
  "finish": {"query": "Denver, CO", "label": "Denver, CO", "lat": 39.74, "lng": -104.96, "resolved_by": "city"},
  "route":  {"distance_miles": 1003.2, "duration_hours": 14.6, "provider": "osrm",
             "geometry": {"type": "LineString", "coordinates": [[-87.68, 41.84], "..."]}},
  "fuel_stops": [
    {"stop": 1, "opis_id": 1234, "name": "…", "address": "I-80, EXIT 284", "city": "West Liberty", "state": "IA",
     "price_per_gallon": 2.987, "lat": 41.57, "lng": -91.26, "mile_marker": 199.5, "miles_off_route": 2.1,
     "fuel_on_arrival_gallons": 3.4, "gallons": 34.95, "cost": 104.41}
  ],
  "summary": {"total_distance_miles": 1003.2, "total_gallons": 100.32, "total_fuel_cost": 289.1,
              "number_of_stops": 3, "average_price_per_gallon": 2.904, "mpg": 10, "max_range_miles": 500,
              "reserve_miles": 50, "stop_cost_usd": 10, "stations_considered": 181},
  "map": {"type": "FeatureCollection", "features": ["route line, start, finish and each stop"]},
  "map_url": "http://127.0.0.1:8000/api/route/map?start=Chicago%2C+IL&finish=Denver%2C+CO",
  "meta": {"external_api_calls": 1, "external_apis": ["osrm"], "route_from_cache": false, "elapsed_ms": 95.0}
}
```

`map` is GeoJSON, so it drops straight into Leaflet, Mapbox or geojson.io.
`map_url` opens the same result drawn on an OpenStreetMap map.

Errors use one shape, `{"error": {"code", "message"}}`:
`400 bad_request`, `422 location_not_found`, `422 no_feasible_fuel_plan`
(a gap between stations longer than the range), `502 routing_unavailable`.

Other endpoints: `GET /api/route/map` (HTML map), `GET /api/health`.

## How it works

1. **Places to coordinates, locally.** City/state, ZIP and `lat,lng` are
   resolved from bundled US ZIP code data (the `zipcodes` package), so this
   step makes no network call. Only free-text input that is none of these
   falls back to Nominatim; set `FR_NOMINATIM_FALLBACK=0` to turn that off.
2. **One routing call.** The route comes from the free OSRM API
   (`router.project-osrm.org`, no key) in a single request with the full
   geometry. Routes are cached, so asking again makes zero external calls.
3. **Stations near the route.** At start-up the price file (stations with
   coordinates added by `geocode_stations`) is loaded into a grid index
   (0.25° cells). The route is resampled every mile, and each nearby station
   is matched to its closest point on the route, which gives its mile marker
   and its distance off the route. Only stations within `corridor_miles` count.
4. **Cheapest stops.** This is the "gas station problem" on a line:
   * The truck leaves with `start_fuel_pct` of a tank (full by default) and
     must arrive with `reserve_miles` left; it buys the difference on the way.
   * `plan_fuel_stops` is the classic greedy rule: if a cheaper station is
     within a tank's reach, buy just enough to get there; otherwise fill up and
     go to the cheapest station in reach. It is optimal for fuel cost and is
     checked against an exhaustive search over hundreds of random routes in
     the tests.
   * Cheapest fuel alone can mean stopping for half a gallon to save a cent.
     `plan_fuel_stops_with_stop_cost` adds a fixed cost per stop and solves
     that exactly with dynamic programming over fuel levels (half-mile steps,
     with a suffix minimum so each station is linear in the number of
     levels). On the Chicago to Denver test route it cuts 7 stops to 3 for about $1 more
     fuel. The stop cost only shapes the plan; the reported total is fuel only.
5. **Rest stops.** A driver can't run a long route in one go, so the plan
   places hours-of-service stops for one driver (FMCSA, simplified): a
   30-minute break by 8 hours of driving and a 10-hour reset by 11 hours.
   Each goes at the last truck stop in reach (within 3 miles of the route).
   Since 2020 an on-duty stop counts as the break, so a fuel stop close to the
   deadline (2 hours for a break, 1 hour for a reset) doubles as the rest.
   The fuel plan then runs again with no stop cost at the rest stops, because
   the truck is parked there anyway, and fuel moves there when that is
   cheaper. `rest_stops[]` gives the type, mile, hours driven, arrival time
   from departure and `combined_with_fuel_stop`. Speed is the router's
   average; the 14-hour window, the 70-hour week and sleeper splits are not
   modelled.
6. **Response** with the route, stops, totals and a GeoJSON map.

## Performance

* **One routing call per new trip.** Geocoding and the station search run
  locally; the only network call is OSRM. Routes are cached for 24 hours in a
  file cache that every gunicorn worker shares, so a repeat trip makes zero
  external calls whichever worker answers. `meta` in each response shows the
  call count, whether the route came from cache, and `elapsed_ms`.
* **About 25 ms of our own work** for a cached Chicago to Denver request
  (measured locally). The stop-cost optimizer runs on NumPy arrays; the first
  pure-Python version took about 190 ms for the same request and gave
  identical plans. On Render's free plan the CPU is shared, so expect more.
* **Station search** is a 0.25-degree grid index over about 6,600 stations,
  6 to 17 ms per route. The station index loads once per process at start-up.
* **Next steps at scale:** self-hosted OSRM or Valhalla instead of the public
  demo server (limited to 1 request per second), Redis so several machines
  share the cache, and live prices in PostGIS.

## Assumptions and limits

* The price file has addresses but no coordinates. Stations are placed at
  their city's centre from ZIP code data (all 7,531 US rows matched), and the
  10-mile corridor absorbs that imprecision. Canadian rows are skipped because
  routes are US-only. Some truck stops appear more than once; the cheapest
  price is kept.
* The truck leaves full and arrives with at least 50 miles of fuel left. The
  trip cost is the diesel bought on the way; the fuel already in the tank was
  bought before the trip. Set `start_fuel_pct` to plan from a part-full tank.
* The price list is thin in places (8 stations in all of California, none
  within 100 miles of Los Angeles). If a part-full truck can't reach a listed
  station, it is assumed to leave with enough to reach the first one, and the
  response says so in `notes`.
* The OSRM demo server is shared and rate-limited. For production, point
  `FR_OSRM_BASE_URL` at a self-hosted OSRM or another provider; only
  `services/routing.py` changes.

## Deploy (Render, free plan)

`render.yaml` is a Render Blueprint: in Render choose **New > Blueprint**,
pick this repository, and it builds one free web service (no database). The
URL then serves the map at `/` and the API at `/api/route`. A `Procfile` is
included for Heroku-style hosts. Free instances sleep when idle, so the first
request after a while takes longer.

## Configuration

Environment variables (defaults in `config/settings.py`): `FR_MAX_RANGE_MILES`,
`FR_MPG`, `FR_RESERVE_MILES`, `FR_START_FUEL_PCT`, `FR_STOP_COST_USD`, `FR_CORRIDOR_MILES`,
`FR_OSRM_BASE_URL`, `FR_NOMINATIM_FALLBACK`, `FR_HTTP_TIMEOUT`,
`DJANGO_SECRET_KEY`, `DJANGO_DEBUG`, `DJANGO_ALLOWED_HOSTS`.

## Layout

```
config/                     Django project (settings, urls)
fuelroute/
  views.py, urls.py         API and map views
  services/geocoding.py     place -> coordinates (local first)
  services/routing.py       OSRM client (one call per route)
  services/stations.py      station catalogue + grid index
  services/optimizer.py     greedy and stop-cost DP planners
  services/hos.py           rest-stop placement and trip timeline
  services/planner.py       ties it together, builds the response
  services/dispatch.py      fleet dispatch: chained truck runs with the fewest empty miles
  management/commands/geocode_stations.py
  data/                     price file and its geocoded copy
  templates/fuelroute/      map.html (route planner), fleet.html (dispatch)
  tests/                    optimizer, rest-stop, geo/index and API tests
docs/postman_collection.json
render.yaml, Procfile          deploy config
```
