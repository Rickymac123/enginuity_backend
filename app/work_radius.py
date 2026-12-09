"""Approximate postcode-centroid distances; never infer a match from missing data."""
import math
import time
from collections import OrderedDict
from threading import Lock
import httpx
from fastapi import HTTPException
from app.uk_eligibility import uk_postcode

_cache = OrderedDict()
_lock = Lock()
MAX_CACHE = 10000

def postcode(value):
    try:
        return uk_postcode(value)
    except HTTPException:
        return None

def lookup_postcodes(values):
    """Only postcodes go to Postcodes.io: no names, IDs, emails or IP forwarding.

    Cache successful coordinates for a day, unknown postcodes for five minutes.
    An outage gives unknown distances and is retried on the next search.
    """
    codes = list(dict.fromkeys(filter(None, (postcode(v) for v in values))))
    found, missing = {}, []
    now = time.monotonic()
    with _lock:
        for code in codes:
            cached = _cache.get(code)
            if cached and cached[0] > now:
                found[code] = cached[1]
                _cache.move_to_end(code)
            else:
                missing.append(code)
    if not missing:
        return found
    # One connection per search, in the provider's documented batches of 100.
    with httpx.Client(timeout=3.0) as client:
        for start in range(0, len(missing), 100):
            if time.monotonic() - now > 8:
                break  # Keep a large cold-cache search bounded; remainder is unknown.
            batch = missing[start:start + 100]
            try:
                response = client.post('https://api.postcodes.io/postcodes', json={'postcodes': batch})
                response.raise_for_status()
                rows = response.json().get('result')
                if not isinstance(rows, list):
                    break
                for row in rows:
                    if not isinstance(row, dict):
                        continue
                    code = postcode(row.get('query'))
                    if code not in batch:
                        continue
                    result = row.get('result')
                    coords = None
                    if isinstance(result, dict):
                        lat, lon = result.get('latitude'), result.get('longitude')
                        if (isinstance(lat, (int, float)) and not isinstance(lat, bool)
                            and isinstance(lon, (int, float)) and not isinstance(lon, bool)
                            and math.isfinite(lat) and math.isfinite(lon)
                            and 49 <= lat <= 61 and -9 <= lon <= 2):
                            coords = (lat, lon)
                    found[code] = coords
                    with _lock:
                        _cache[code] = (time.monotonic() + (86400 if coords else 300), coords)
                        _cache.move_to_end(code)
                        while len(_cache) > MAX_CACHE:
                            _cache.popitem(last=False)
            except (httpx.HTTPError, ValueError, TypeError, AttributeError):
                break
    return found

def miles_between(a, b):
    lat1, lon1, lat2, lon2 = map(math.radians, (*a, *b))
    h = math.sin((lat2-lat1)/2)**2 + math.cos(lat1)*math.cos(lat2)*math.sin((lon2-lon1)/2)**2
    return 3958.7613 * 2 * math.asin(math.sqrt(min(1, max(0, h))))

def radius_details(job, talent, coordinates=None):
    result = {'distance_miles': None, 'within_work_radius': None, 'radius_status': 'unknown'}
    radius = talent.work_radius_miles
    if radius is None or isinstance(radius, bool) or not isinstance(radius, (int, float)) or not math.isfinite(radius) or radius < 0:
        return {**result, 'radius_status': 'not_set'}
    job_code, home_code = postcode(job.postcode), postcode(talent.postcode)
    if not job_code or not home_code:
        return result
    if coordinates is None:
        coordinates = lookup_postcodes([job_code, home_code])
    a, b = coordinates.get(job_code), coordinates.get(home_code)
    if a is None or b is None:
        return result
    miles = miles_between(a, b)
    within = miles <= radius
    return {'distance_miles': round(miles, 1), 'within_work_radius': within,
            'radius_status': 'within' if within else 'outside'}
