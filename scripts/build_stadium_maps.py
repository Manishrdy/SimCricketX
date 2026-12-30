"""Build the country outlines used by the stadium catalogue.

Writes static/images/stadium-maps.svg (one symbol per country) and
config/stadium_maps.json (how to place a latitude and longitude on each).

Source: Natural Earth 1:10m map units (public domain), from
https://github.com/nvkelso/natural-earth-vector (geojson/ne_10m_admin_0_map_units.geojson).
India comes from geojson/ne_10m_admin_0_countries_ind.geojson, which draws the
official Indian borders. This is deliberate: do not rebuild it from the first file.
Only needed when a new country joins the catalogue:

    python scripts/build_stadium_maps.py ne_10m_admin_0_map_units.geojson ne_10m_admin_0_countries_ind.geojson
"""
import json
import math
from pathlib import Path
import re
import sys

WIDTH, HEIGHT, PAD = 240, 200, 12
# Catalogue country -> map units, and an optional (west, south, east, north)
# box that leaves out far-off islands which would shrink the mainland.
COUNTRIES = {
    'Australia': (['Australia'], (110, -45, 155, -9)),
    'Bangladesh': (['Bangladesh'], None),
    'Canada': (['Canada'], None),
    'England & Wales': (['England', 'Wales'], None),
    'Hong Kong': (['Hong Kong S.A.R.'], None),
    'India': (['India'], None),
    'Ireland': (['Ireland', 'Northern Ireland'], None),
    'Kenya': (['Kenya'], None),
    'Malaysia': (['Malaysia'], None),
    'Namibia': (['Namibia'], None),
    'Nepal': (['Nepal'], None),
    'Netherlands': (['Netherlands'], None),
    'New Zealand': (['New Zealand'], (166, -48, 179.5, -34)),
    'Oman': (['Oman'], None),
    'Pakistan': (['Pakistan'], None),
    'Papua New Guinea': (['Papua New Guinea', 'Bougainville'], None),
    'Scotland': (['Scotland'], None),
    'South Africa': (['South Africa'], (16, -36, 34, -21)),
    'Sri Lanka': (['Sri Lanka'], None),
    'United Arab Emirates': (['United Arab Emirates'], None),
    'United States': (['United States of America'], (-126, 24, -66, 50)),
    'West Indies': (['Jamaica', 'Antigua', 'Barbuda', 'Saint Kitts and Nevis', 'Dominica', 'Saint Lucia',
                     'Saint Vincent and the Grenadines', 'Barbados', 'Grenada', 'Trinidad and Tobago', 'Guyana'], None),
    'Zimbabwe': (['Zimbabwe'], None),
}


def simplify(points, tolerance):
    """Douglas-Peucker, without recursion."""
    keep, stack = {0, len(points) - 1}, [(0, len(points) - 1)]
    while stack:
        first, last = stack.pop()
        (ax, ay), (bx, by) = points[first], points[last]
        length = math.hypot(bx - ax, by - ay)
        worst, index = 0, None
        for i in range(first + 1, last):
            px, py = points[i]
            gap = (abs((bx - ax) * (ay - py) - (ax - px) * (by - ay)) / length if length
                   else math.hypot(px - ax, py - ay))
            if gap > worst:
                worst, index = gap, i
        if worst > tolerance:
            keep.add(index)
            stack += [(first, index), (index, last)]
    return [points[i] for i in sorted(keep)]


def area(ring):
    return abs(sum(a[0] * b[1] - b[0] * a[1] for a, b in zip(ring, ring[1:]))) / 2


def build(units, names, box):
    rings = []
    for name in names:
        geometry = units[name]
        polygons = geometry['coordinates'] if geometry['type'] == 'MultiPolygon' else [geometry['coordinates']]
        for polygon in polygons:
            xs, ys = zip(*(point[:2] for point in polygon[0]))
            if box is None or (box[0] <= min(xs) and max(xs) <= box[2] and box[1] <= min(ys) and max(ys) <= box[3]):
                rings += polygon
    lons, lats = zip(*(point[:2] for ring in rings for point in ring))
    west, east, south, north = min(lons), max(lons), min(lats), max(lats)
    squeeze = math.cos(math.radians((south + north) / 2))
    scale = min((WIDTH - 2 * PAD) / ((east - west) * squeeze), (HEIGHT - 2 * PAD) / (north - south))
    # x = left + lon * x_scale and y = top - lat * scale place a city on the map.
    x_scale = squeeze * scale
    left = (WIDTH - (east - west) * x_scale) / 2 - west * x_scale
    top = (HEIGHT - (north - south) * scale) / 2 + north * scale
    path = []
    for ring in rings:
        points = [(left + p[0] * x_scale, top - p[1] * scale) for p in ring]
        if area(points) < (.05 if len(names) > 4 else .5):
            continue
        points = [(round(x, 1), round(y, 1)) for x, y in simplify(points, .3)]
        if len(points) > 3:
            path.append('M' + 'L'.join(f'{x:g} {y:g}' for x, y in points[:-1]) + 'Z')
    return {'path': ''.join(path), 'place': [round(v, 5) for v in (left, x_scale, top, scale)]}


def load(source):
    features = json.loads(Path(source).read_text(encoding='utf-8'))['features']
    return {f['properties'].get('GEOUNIT') or f['properties'].get('geounit'): f['geometry'] for f in features}


def main(source, india_source):
    units = load(source)
    units['India'] = load(india_source)['India']
    maps = {country: build(units, *spec) for country, spec in COUNTRIES.items()}
    root = Path(__file__).resolve().parent.parent
    symbols = []
    for country, item in maps.items():
        item['id'] = re.sub('[^a-z]+', '-', country.lower())
        path = item.pop('path')
        symbols.append(f'<symbol id="{item["id"]}" viewBox="0 0 {WIDTH} {HEIGHT}"><path d="{path}"/></symbol>')
        print(f'{country:22} {len(path):6} bytes')
    sprite = root / 'static' / 'images' / 'stadium-maps.svg'
    sprite.write_text('<svg xmlns="http://www.w3.org/2000/svg">\n<!-- Natural Earth, public domain. Built by scripts/build_stadium_maps.py -->\n'
                      + '\n'.join(symbols) + '\n</svg>\n', encoding='utf-8')
    target = root / 'config' / 'stadium_maps.json'
    target.write_text('{\n' + ',\n'.join(f'  {json.dumps(k)}: {json.dumps(v)}' for k, v in maps.items()) + '\n}\n',
                      encoding='utf-8')
    print('total', sprite.stat().st_size)


if __name__ == '__main__':
    main(*sys.argv[1:3])
