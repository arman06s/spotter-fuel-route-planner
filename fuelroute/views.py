import json
import logging
from urllib.parse import urlencode

from django.http import HttpRequest, JsonResponse
from django.shortcuts import render
from django.urls import reverse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_GET, require_http_methods

from .services.dispatch import DispatchError, build_board, solve
from .services.geocoding import GeocodingError, suggest
from .services.optimizer import InfeasibleRoute
from .services.planner import PlanOptions, plan_trip
from .services.routing import RoutingError
from .services.stations import get_station_index

logger = logging.getLogger(__name__)


class BadRequest(ValueError):
    pass


def _params(request: HttpRequest) -> dict:
    if request.method == "POST":
        if request.content_type == "application/json":
            try:
                data = json.loads(request.body or b"{}")
            except json.JSONDecodeError as exc:
                raise BadRequest("Body is not valid JSON.") from exc
            if not isinstance(data, dict):
                raise BadRequest("JSON body must be an object.")
            return data
        return request.POST.dict()
    return request.GET.dict()


def _float(data: dict, key: str, default: float, lo: float, hi: float) -> float:
    if data.get(key) in (None, ""):
        return default
    try:
        value = float(data[key])
    except (TypeError, ValueError) as exc:
        raise BadRequest(f"'{key}' must be a number.") from exc
    if not lo <= value <= hi:
        raise BadRequest(f"'{key}' must be between {lo:g} and {hi:g}.")
    return value


MAX_VIA = 8


def _via(data: dict) -> list[str]:
    """Waypoints in order: a JSON list, or one string separated by '|'."""
    raw = data.get("via") or []
    items = raw if isinstance(raw, list) else str(raw).split("|")
    via = [str(v).strip() for v in items if str(v).strip()]
    if len(via) > MAX_VIA:
        raise BadRequest(f"Up to {MAX_VIA} 'via' stops per route.")
    return via


def _parse(request: HttpRequest) -> tuple[str, str, PlanOptions]:
    data = _params(request)
    start = str(data.get("start") or "").strip()
    finish = str(data.get("finish") or "").strip()
    if not start or not finish:
        raise BadRequest("Both 'start' and 'finish' are required, e.g. start=Chicago, IL&finish=Denver, CO")
    d = PlanOptions.defaults()
    corridor = _float(data, "corridor_miles", d.corridor_miles, 0.5, 50)
    max_range = _float(data, "max_range_miles", d.max_range_miles, 100, 2500)
    mpg = _float(data, "mpg", d.mpg, 2, 40)
    reserve = _float(data, "reserve_miles", min(d.reserve_miles, max_range / 2), 0, max_range / 2)
    stop_cost = _float(data, "stop_cost", d.stop_cost, 0, 500)
    start_pct = _float(data, "start_fuel_pct", d.start_fuel_pct, 0, 100)
    return start, finish, PlanOptions(corridor, reserve, max_range, mpg, stop_cost, start_pct)


def _flag(data: dict, key: str) -> bool:
    return str(data.get(key, "")).lower() in ("1", "true", "yes", "on")


def _error(status: int, code: str, message: str, **extra) -> JsonResponse:
    return JsonResponse({"error": {"code": code, "message": message, **extra}}, status=status)


def _plan(request: HttpRequest, include_corridor: bool = False) -> tuple[dict | None, JsonResponse | None]:
    try:
        start, finish, opts = _parse(request)
        data = _params(request)
        include_corridor = include_corridor or _flag(data, "include_corridor")
        return plan_trip(start, finish, opts, include_corridor=include_corridor, via=_via(data)), None
    except BadRequest as exc:
        return None, _error(400, "bad_request", str(exc))
    except GeocodingError as exc:
        return None, _error(422, "location_not_found", str(exc))
    except InfeasibleRoute as exc:
        return None, _error(422, "no_feasible_fuel_plan", str(exc), at_mile=round(exc.at_mile, 1))
    except RoutingError as exc:
        logger.warning("Routing failed: %s", exc)
        return None, _error(502, "routing_unavailable", str(exc))


@csrf_exempt
@require_http_methods(["GET", "POST"])
def route(request: HttpRequest) -> JsonResponse:
    result, err = _plan(request)
    if err:
        return err
    result["map_url"] = request.build_absolute_uri(
        reverse("fuelroute:route-map") + "?" + urlencode({"start": result["start"]["query"], "finish": result["finish"]["query"],
                   **({"via": "|".join(v["query"] for v in result["via"])} if result["via"] else {})})
    )
    return JsonResponse(result)


@require_GET
def places(request: HttpRequest) -> JsonResponse:
    """Search-box suggestions: cities, ZIP codes or coordinates. Local only, no external calls."""
    q = request.GET.get("q", "")[:80]
    resp = JsonResponse({"query": q, "results": suggest(q)})
    resp["Cache-Control"] = "public, max-age=86400"
    return resp


@require_GET
def route_map(request: HttpRequest):
    """The planner UI. With start and finish it renders the plan server-side
    (shareable link, works without JS); the page then re-plans in place via the API."""
    form = {k: request.GET.get(k, "") for k in ("start", "finish")}
    if not (form["start"] and form["finish"]):
        return render(request, "fuelroute/map.html", {**form, "defaults": _defaults()})
    result, err = _plan(request, include_corridor=True)
    if err:
        message = json.loads(err.content)["error"]["message"]
        return render(request, "fuelroute/map.html", {**form, "error": message, "defaults": _defaults()},
                      status=err.status_code)
    return render(request, "fuelroute/map.html", {**form, "result": result, "defaults": _defaults()})


def _defaults() -> dict:
    d = PlanOptions.defaults()
    return {"mpg": d.mpg, "max_range_miles": d.max_range_miles, "reserve_miles": d.reserve_miles,
            "stop_cost": d.stop_cost, "corridor_miles": d.corridor_miles, "start_fuel_pct": d.start_fuel_pct}


def _median_price() -> float:
    prices = sorted(s.price for s in get_station_index().stations)
    return prices[len(prices) // 2]


@csrf_exempt
@require_http_methods(["POST"])
def dispatch(request: HttpRequest) -> JsonResponse:
    """Plan each truck's run as a chain of loads with the fewest empty miles.
    JSON body: {"trucks": [{"id", "at", "home"?}], "loads": [{"id", "pickup", "dropoff"}],
    "max_empty_miles"?: 600, "max_days"?: 5, "max_loads_per_truck"?: 4, "plan_fuel"?: true, "mpg"?: 10}."""
    try:
        data = _params(request)
        mpg = _float(data, "mpg", PlanOptions.defaults().mpg, 2, 40)
        result = solve(build_board(data, mpg, _median_price()))
    except (BadRequest, DispatchError) as exc:
        return _error(400, "bad_request", str(exc))
    except GeocodingError as exc:
        return _error(422, "location_not_found", str(exc))
    return JsonResponse(result)


@require_GET
def fleet(request: HttpRequest):
    return render(request, "fuelroute/fleet.html")


@require_GET
def health(request: HttpRequest) -> JsonResponse:
    return JsonResponse({"status": "ok", "stations_loaded": len(get_station_index())})


@require_GET
def index(request: HttpRequest):
    return render(request, "fuelroute/map.html", {"start": "", "finish": "", "defaults": _defaults()})
