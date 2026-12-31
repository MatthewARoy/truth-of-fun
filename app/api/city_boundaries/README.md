# City filters

The three GeoJSON geometries come from the US Census Bureau's
[2025 TIGER/Line California places](https://www2.census.gov/geo/tiger/TIGER2025/PLACE/tl_2025_06_place.zip).
Each filename is a place GEOID. Oakland is 0653000, San Francisco is 0667000
and San Jose is 0668000. These are geographic snapshots for finding events.
They require no live geocoder and keep the original rings and holes.

To reproduce them with PostGIS, unzip the Census archive and load it into
a scratch database with the PostGIS extension enabled. From this directory,
with the shapefile in the working directory and PGDATABASE set to the scratch
database, run

```sh
shp2pgsql -s 4269 -D -W UTF-8 tl_2025_06_place.shp places | psql -v ON_ERROR_STOP=1
for id in 0653000 0667000 0668000; do
    psql -tA -v ON_ERROR_STOP=1 -c \
        "SELECT ST_AsGeoJSON(ST_Transform(geom,4326),6) FROM places WHERE geoid = '$id'" \
        > "$id.geojson"
done
```

The API checks usable event points against these boundaries. For low-confidence
locations, a city listed as a separate address component can still support
discovery. A match never changes a point's confidence or its eligibility for
radius search or navigation.
