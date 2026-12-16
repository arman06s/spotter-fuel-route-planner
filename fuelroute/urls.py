from django.urls import path

from . import views

app_name = "fuelroute"

urlpatterns = [
    path("", views.index, name="index"),
    path("api/health", views.health, name="health"),
    path("api/route", views.route, name="route"),
    path("api/route/map", views.route_map, name="route-map"),
    path("api/places", views.places, name="places"),
    path("api/dispatch", views.dispatch, name="dispatch"),
    path("fleet", views.fleet, name="fleet"),
]
