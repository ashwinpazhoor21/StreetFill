# StreetFill

Every street you've run, and the ones you haven't.

StreetFill tracks which streets in your city you have covered on foot and plans runs over the ones you haven't. It reads the runs already recorded in Apple Health, matches each GPS trace to street segments, reports coverage per street and per neighborhood, and generates routes of a chosen distance that favor streets that are new to you.

The iPhone app is in development. What exists today is the Python reference implementation in [`pipeline/`](pipeline/): the street-data pipeline, the matcher and the route generator, about 7,300 lines with 398 tests. The Swift app will be ported from it, and shared fixtures keep the two in agreement.

<img src="docs/assets/route-preview.png" alt="Route preview: a 4.91 mile loop through Lincoln Park, Chicago" width="620">

*Output of `streetfill routes` for a 5 mile loop in Lincoln Park, Chicago, preferring parks and water. Map data © OpenStreetMap contributors.*

- **Landing page:** https://ashwinpazhoor21.github.io/StreetFill/
- **Design mockups:** https://ashwinpazhoor21.github.io/StreetFill/mockups/
- **Product and build plan:** [docs/product/product-plan.md](docs/product/product-plan.md)
- **Market research:** [docs/research/](docs/research/)

## Why

Runners who want to cover every street in their city have two problems. Workout apps record where you ran but not what is left, and route generators know nothing about your history, so they keep sending you down the same roads. Turning a noisy GPS trace into "these street segments were run" is also harder than it looks: a path beside a road, the two sides of a divided boulevard and a corner cut short all look alike from a phone's GPS.

## How it works

```mermaid
flowchart LR
    osm[OpenStreetMap<br/>Overpass API] --> build[build-pack]
    dem[USGS 3DEP<br/>elevation] --> build
    bounds[City and neighborhood<br/>boundaries] --> build
    build --> pack[(Street pack<br/>SQLite)]
    health[Apple Health<br/>export] --> match[match]
    pack --> match
    match --> coverage[Coverage per street<br/>and neighborhood]
    pack --> routes[routes]
    coverage --> routes
    routes --> out[GPX courses and<br/>HTML preview]
```

### 1. Street packs

`streetfill build-pack` turns OpenStreetMap data into one versioned SQLite file per city (schema v8).

- Streets and paths are separate layers, so the street percentage counts streets only and trails have their own totals.
- Sidewalks are left out because a run on a sidewalk is credited to its street. Paths mapped beside a road as their own way would take that credit instead, so they are detected (sampled every 10 m, within 20 m of a street heading the same way, unnamed or named after it) and left out too.
- Major roads mapped with no sidewalk still count toward coverage, but routes are never sent along them.
- Edges are cut at city and neighborhood boundaries, so neighborhood lengths add up to the city total.
- Each edge carries an elevation profile from USGS 3DEP tiles and scenery flags for water, beaches, parks and landmarks nearby.
- `validate` and `stage` check a pack before it is published and block a release when street length or counts change by more than 3% from the last version.

### 2. Matching runs to streets

`streetfill match` streams an Apple Health export (the XML is often hundreds of megabytes) and matches every outdoor run, walk and hike.

- Each street edge has checkpoints along it. A GPS point visits a checkpoint when it is within the edge's radius (20 m, wider for major roads) and the run is heading within 30° of the street's direction.
- When a street and a path run side by side, the one the route follows more closely over a 100 m window gets the credit.
- A point that sits within 3 m of two different streets credits neither.
- A street is complete at 90% of its checkpoints. Coverage is reported per street, per trail and per neighborhood, and `report` draws it as a self-contained HTML map.

### 3. Route generation

`streetfill routes` builds a weighted routing graph from the pack and proposes up to three routes.

- Each edge costs its length times factors for terrain, quiet streets, reuse, newness and scenery.
- Candidate loops go out on 24 compass bearings. Their waypoints snap to rewarding nodes and are joined with A*, with a reuse penalty so a loop comes home a different way.
- Each candidate is fitted to the target distance by adjusting its radius. Only routes within ±5% of the target are offered.
- Candidates are scored on distance fit, share of new streets, terrain, scenery, highlights, repeats, turns and dead ends. The three best are chosen so that no two share 40% or more of their length.
- Output is one GPX track per option, which watches import as a course, and an HTML preview with the map, elevation profile, highlights and neighborhood gains.

## Try it

Python 3.11 or newer. The pipeline uses only the standard library; `pytest` is the one development dependency.

```bash
git clone https://github.com/ashwinpazhoor21/StreetFill.git
cd StreetFill/pipeline
python3 -m venv .venv && source .venv/bin/activate
pip install -e '.[dev]'
pytest
```

Build a pack for part of Chicago (the box is south, west, north, east) and generate three 5 mile loops:

```bash
streetfill build-pack --bbox 41.905,-87.665,41.932,-87.629 --fetch-features --out out/pack.sqlite --save-osm out/area.json
streetfill routes --pack out/pack.sqlite --start 41.9165,-87.6535 --distance 5mi --scenery water,park --seed 3 --out-dir out/routes
```

```
wrote out/pack.sqlite: 122 streets (111.9 km), 1061 paths and trails (51.4 km), 3169 edges in 82.1s
option 1: 4.91 mi loop (-1.8%), no elevation, 99% new, 31 highlights, score -1.63
option 2: 5.07 mi loop (+1.5%), no elevation, 99% new, 28 highlights, score -1.61
option 3: 5.14 mi loop (+2.8%), no elevation, 100% new, 32 highlights, score -0.49
```

Open `out/routes/preview.html` to see them. The numbers above are from a December 2026 download and will drift as OpenStreetMap changes. Without `--coverage`, every street counts as new. The public Overpass server is sometimes busy; if the download fails, retry or pass another server with `--overpass-url`.

Matching your own runs, elevation, neighborhoods and publishing are covered in [pipeline/README.md](pipeline/README.md).

## Engineering notes

- **Tests and CI.** 398 pytest tests run on Python 3.11 and 3.12 in GitHub Actions.
- **Reference implementation first.** The matcher and route generator are written and measured in Python before any iOS code. `streetfill fixtures` writes synthetic routes with their expected results, and the Swift port has to reproduce them.
- **Validation gates.** The product plan sets two gates before app work starts: matching accuracy of 95% or higher against hand-labelled streets, and my own ratings of 20 generated routes. The tooling for both is built; the runs themselves need my Health data and are tracked in the open issues.
- **Privacy.** Health exports hold location history. They are read in place, outputs go to git-ignored folders, and no location data is in this repository.
- **Small changes.** The work is split into milestones and merged as small pull requests, each linked to an issue. Bugs found on real data each got their own fix and test.

## Status

| Milestone | Status |
|---|---|
| Street-pack pipeline (paths, boundaries, elevation, scenery, highlights, validation, publishing) | Done |
| Reference matcher and Gate 1 tooling | Done; the Gate 1 run on real Health data is open ([#7](https://github.com/ashwinpazhoor21/StreetFill/issues/7)) |
| Route generator (loops, out-and-backs, scoring, GPX and HTML preview) | Done; the Gate 2 ratings are open ([#17](https://github.com/ashwinpazhoor21/StreetFill/issues/17)) |
| iOS app, TestFlight, launch | Not started |

Phasing follows Option B in the product plan (section 12): v1 with route discovery first, and a friends release after it.

## Repository layout

```
pipeline/           Python reference implementation and its tests
  src/streetfill/   pack builder, Health export reader, matcher, route generator, CLI
  tests/            pytest suite
  fixtures/         shared fixtures for the Swift port
  cities/           per-city build settings
docs/               GitHub Pages site and product documentation
  index.html        landing page
  mockups/          UI mockups (self-contained HTML)
  product/          product and build plan
  research/         market research behind the product decision
```

The landing page's waitlist form posts to `WAITLIST_ENDPOINT` at the bottom of `docs/index.html`. It is empty until a form service is chosen, and until then the form tells visitors that sign-ups open soon.

Street packs carry OpenStreetMap data, © OpenStreetMap contributors, under the ODbL. Data sources and their licences are listed in [pipeline/DATA_SOURCES.md](pipeline/DATA_SOURCES.md).
