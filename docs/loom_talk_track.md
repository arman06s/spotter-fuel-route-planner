# Loom talk track (under 5 minutes)

**0:00 Intro (20s).** What it does: start and finish in the USA in, route,
cheapest fuel stops and total cost out. Django 6.1, no database.

**0:20 Postman demo (1m 45s).**
1. `Chicago to Denver`: point at `summary.total_fuel_cost`, `number_of_stops`,
   each stop's `mile_marker`, `gallons`, `cost`, and `meta.external_api_calls = 1`.
2. Send it again: `route_from_cache: true`, `external_api_calls: 0`, faster.
3. Open `map_url` in the browser: route line and stops on the map.
4. `New York to Los Angeles` (POST JSON): longer trip, more stops.
5. `stop_cost=0`: a few cents cheaper but more, smaller stops. Explain why the
   default charges $10 per stop when choosing.
6. One error request: clean 400/422 JSON.

**2:05 Code overview (2m 15s).**
* `services/geocoding.py`: city/ZIP/lat,lng resolved offline from ZIP data, so
  the only network call is routing.
* `services/routing.py`: one OSRM call with full geometry; cached.
* `management/commands/geocode_stations.py` + `services/stations.py`: price
  file gets coordinates once; grid index finds stations within 10 miles and
  their mile markers.
* `services/optimizer.py`: greedy "gas station problem" (optimal on fuel cost,
  proven against brute force in tests) and the per-stop-cost DP.
* `services/planner.py` + `views.py`: response shape, errors.
* `tests/`: 32 tests, run offline in about 2 seconds.

**4:20 Trade-offs (30s).** Stations placed at city centre (no coordinates in
the file); 50-mile reserve at both ends; OSRM demo server is rate-limited, swap
the base URL for production.
