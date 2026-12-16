# 🚻 Nearest Toilet

A small, self-hosted web app that finds the nearest public toilet in **the UK and Ireland**. Open it on your phone, tap "use my location" (or type a shop, street, town or postcode) and it lists the closest toilets with walking directions.

It uses free [OpenStreetMap](https://www.openstreetmap.org/) data. There are no accounts, no ads and no tracking.

## Features

- **Nearest first**, with distance, a mini map and one-tap walking directions in Google Maps or Apple Maps
- **Filters:** ♿ accessible, free, baby change, Changing Places, open now, public only
- **Useful details** where OpenStreetMap has them: opening hours, fees, RADAR key needed, and Changing Places (hoist and bench)
- **Shops and cafés with toilets** (supermarkets, department stores, cafés, pubs, libraries), shown separately from public toilets
- **Search** by place name or postcode, with your recent places remembered on your phone
- **Problem reports:** visitors can flag a toilet as closed, missing or private, and the warning shows for everyone. A toilet reported missing twice is hidden until someone confirms it's back. Reports only store which toilet, what was wrong and when.
- **Installable** on a home screen, like an app

## Privacy

Your location is only used to answer that one search. It isn't logged or stored. The server keeps its own copy of the toilet data, so your searches don't go to OpenStreetMap at all.

## Running it

It's Python only, using just the standard library.

**With Docker:**

```bash
docker compose up -d
```

Then open `http://<your-server>:8091`.

**Without Docker:**

```powershell
$env:DATA_DIR = "$PWD\data"
python server.py
```

On first start it downloads every public toilet in Great Britain and Ireland from OpenStreetMap's Overpass API. That takes a few minutes, and the data then refreshes itself once a week. It's saved in the data folder as `toilets.json`.

> Location only works over **HTTPS** (or on `localhost`), because phones block it on plain `http://`. Put it behind a reverse proxy or a tunnel with a certificate before sharing it.

## Settings (environment variables)

| Variable | Default | What it is |
|---|---|---|
| `PORT` | `8091` | Port to listen on |
| `HOST` | `0.0.0.0` | Address to listen on |
| `DATA_DIR` | `/data` | Where the toilet data and reports are kept |

Toilet data © OpenStreetMap contributors, available under the Open Database License.
