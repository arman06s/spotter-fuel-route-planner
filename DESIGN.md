# Design notes: Fuel Route Planner UI

## What it is, for whom
A planning tool for a dispatcher or fleet manager at a desk: enter a lane, read
the cost, the stops and the driver's rest plan, share the link. Second reader:
an engineer reviewing the API, who wants to see the data, not decoration.
The first screen is the working planner.

## Feel
Exact, calm, road-worthy.

## Reference
US highway signage (FHWA guide signs: green for routes, blue for services) and
a paper road atlas: flat colour, thin rules, legible numbers, nothing glowing.

## Tokens
Type
- UI: Public Sans (the US government's open typeface, close to signage lettering).
- Numbers: IBM Plex Mono, tabular.
- Scale: 12 / 13 / 14 / 16 / 20 / 28 px. Letter spacing 0 everywhere.
  28 px is used once, for the trip's fuel cost.

Colour (OKLCH)
| token | light | dark | use |
|---|---|---|---|
| --bg | 98.5% 0 0 | 17% 0.004 250 | page behind the map |
| --surface | 100% 0 0 | 20.5% 0.004 250 | sidebar, popups |
| --sunken | 96.5% 0.003 250 | 24% 0.005 250 | fields, hover rows |
| --line | 90.5% 0.004 250 | 31% 0.006 250 | hairlines |
| --text | 23% 0.01 250 | 94% 0.004 250 | body |
| --muted | 51% 0.012 250 | 69% 0.01 250 | labels |
| --route (accent) | 48% 0.11 158 | 72% 0.13 158 | route, primary action, start |
| --fuel | 47% 0.15 258 | 72% 0.12 258 | fuel stops, tank line |
| --rest | 32% 0.015 250 | 86% 0.01 250 | rest stops |
| --finish / --bad | 53% 0.18 28 | 70% 0.16 28 | finish pin, reserve, errors |

Price scale (data only): 62% 0.15 150 to 77% 0.15 80 to 58% 0.19 28.

Space: 4 / 8 / 12 / 16 / 24. Radius: 4 (pills), 6 (controls), 50% (pins).
Shadow: one, only on things that float over the map (popups, map buttons).

## Rules
- Sidebar is one flush column with sections split by hairlines. No cards,
  no cards inside cards, no glass, no gradients, no glow.
- Motion only where it carries meaning: the route draws once, the replay
  moves the truck. No pulsing rings, sheens or shimmer.
- No help text on screen; tooltips on icons.
