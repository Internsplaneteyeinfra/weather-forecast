from fastapi import FastAPI, Query, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import Response
import httpx
import uvicorn
from cachetools import TTLCache
import xml.etree.ElementTree as ET
import math
import random
from io import BytesIO
from PIL import Image
from typing import List, Dict, Optional, Tuple
import asyncio

app = FastAPI(title="Weather Visualization API")

# CORS middleware
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


API_KEY = "69a7059d01e243e4b7293109261201"
C_BASE_URL = "https://api.weatherapi.com/v1/current.json"

REGION_KML_PATH = "palus_taluka.kml"
VILLAGES_KML_PATH = "palus_villages.kml"

cache = TTLCache(maxsize=1000, ttl=3600)  

# Weather data cache for villages
WEATHER_CACHE = {
    "villages": {}, 
    "region_polygon": None,
    "village_polygons": {}, 
    "spatial_points": [],  
    "bounds": None
}

# ==================== KML PARSING ====================
# Convert raw KML coordinate text into usable latitude/longitude points.
def parse_kml_coordinates(coords_string: str) -> List[Tuple[float, float]]:
    """
    Parse KML coordinates string into list of (lat, lon) tuples.
    Format: "lon1,lat1,alt1 lon2,lat2,alt2 ..."
    """
    coords = []
    for point_str in coords_string.strip().split():
        parts = point_str.split(',')
        if len(parts) >= 2:
            lon = float(parts[0])
            lat = float(parts[1])
            coords.append((lat, lon))  # Return as (lat, lon)
    return coords

def parse_kml_file(REGION_KML_PATH: str) -> Dict:
    """
    Parse KML file and extract polygons.
    Returns dict with region and villages.
    """
    tree = ET.parse(REGION_KML_PATH)
    root = tree.getroot()
    
    # Handle namespace
    ns = {'kml': 'http://www.opengis.net/kml/2.2'}
    
    result = {
        "region": None,
        "villages": []
    }
    
    # Find all Placemarks
    placemarks = root.findall('.//kml:Placemark', ns)
    
    for placemark in placemarks:
        name_elem = placemark.find('kml:name', ns)
        name = name_elem.text if name_elem is not None else "Unnamed"
        
        # Find coordinates in Polygon
        polygon = placemark.find('.//kml:Polygon', ns)
        if polygon is not None:
            linear_ring = polygon.find('.//kml:LinearRing', ns)
            if linear_ring is not None:
                coords_elem = linear_ring.find('kml:coordinates', ns)
                if coords_elem is not None and coords_elem.text:
                    coords = parse_kml_coordinates(coords_elem.text)
                    if len(coords) >= 3:  # Valid polygon
                        if "Palus" in name or result["region"] is None:
                            result["region"] = {
                                "name": name,
                                "polygon": coords
                            }
                        else:
                            result["villages"].append({
                                "name": name,
                                "polygon": coords
                            })
    
    return result

def get_polygon_center(polygon: List[Tuple[float, float]]) -> Tuple[float, float]:
    """Calculate centroid of polygon."""
    if not polygon:
        return None
    lat_sum = sum(p[0] for p in polygon)
    lon_sum = sum(p[1] for p in polygon)
    return (lat_sum / len(polygon), lon_sum / len(polygon))

def get_polygon_bounds(polygon: List[Tuple[float, float]]) -> Dict:
    """Get bounding box of polygon."""
    if not polygon:
        return None
    lats = [p[0] for p in polygon]
    lons = [p[1] for p in polygon]
    return {
        "min_lat": min(lats),
        "max_lat": max(lats),
        "min_lon": min(lons),
        "max_lon": max(lons)
    }

def point_in_polygon(lat: float, lon: float, polygon: List[Tuple[float, float]]) -> bool:
    """Ray casting algorithm to check if point is inside polygon."""
    if not polygon or len(polygon) < 3:
        return False
    
    poly = polygon[:]
    if poly[0] != poly[-1]:
        poly.append(poly[0])
    
    inside = False
    j = len(poly) - 1
    
    for i in range(len(poly) - 1):
        xi, yi = poly[i]  # lat, lon
        xj, yj = poly[j]
        
        if ((yi > lon) != (yj > lon)):
            if yj != yi:
                x_intersect = (lon - yi) * (xj - xi) / (yj - yi) + xi
                if lat < x_intersect:
                    inside = not inside
        j = i
    
    return inside

# ==================== WEATHER API ====================

async def get_weather_for_location(lat: float, lon: float) -> Dict:
    """
    Fetch current weather from WeatherAPI for given coordinates.
    Reuses the same logic as /current-weather endpoint.
    """
    cache_key = f"weather_{lat}_{lon}"
    
    # Check cache
    if cache_key in cache:
        return cache[cache_key]
    
    q = f"{lat},{lon}"
    params = {"key": API_KEY, "q": q, "aqi": "yes"}
    
    try:
        async with httpx.AsyncClient(timeout=15) as client:
            r = await client.get(C_BASE_URL, params=params)
            if r.status_code != 200:
                raise HTTPException(502, f"WeatherAPI error: {r.text}")
            
            data = r.json()
            
            if "error" in data:
                err = data["error"]
                code = err.get("code")
                message = err.get("message", "Unknown WeatherAPI error")
                raise HTTPException(429 if code == 2007 else 502, detail=message)
            
            current = data["current"]
            weather_data = {
                "temperature_c": current["temp_c"],
                "humidity": current["humidity"],
                "wind_kph": current["wind_kph"],
                "precip_mm": current["precip_mm"],
                "location": data["location"]["name"],
                "latitude": lat,
                "longitude": lon
            }
            
            cache[cache_key] = weather_data
            return weather_data
            
    except httpx.TimeoutException:
        raise HTTPException(504, "WeatherAPI timeout")
    except Exception as e:
        raise HTTPException(500, f"Error fetching weather: {str(e)}")

# ==================== TEMPERATURE COLOR MAPPING ====================


def get_temperature_color(temp: float, min_temp: float, max_temp: float) -> Tuple[int, int, int]:
    """
    Windy-style temperature color palette
    """

    if min_temp == max_temp:
        return (255, 255, 0)

    # Clamp
    temp = max(min_temp, min(max_temp, temp))
    t = (temp - min_temp) / (max_temp - min_temp)

    # Windy-like color scale
    palette = [
        (0.00, (0, 0, 130)),      # deep blue
        (0.15, (0, 80, 255)),     # blue
        (0.30, (0, 200, 255)),    # cyan
        (0.45, (255, 255, 0)),    # yellow
        (0.60, (255, 165, 0)),    # orange
        (0.75, (255, 80, 0)),     # red-orange
        (1.00, (180, 0, 0)),      # dark red
    ]

    for i in range(len(palette) - 1):
        t1, c1 = palette[i]
        t2, c2 = palette[i + 1]
        if t1 <= t <= t2:
            f = (t - t1) / (t2 - t1)
            return (
                int(c1[0] + f * (c2[0] - c1[0])),
                int(c1[1] + f * (c2[1] - c1[1])),
                int(c1[2] + f * (c2[2] - c1[2])),
            )

    return palette[-1][1]


def get_humidity_color(humidity: float) -> Tuple[int, int, int]:
    """Map humidity to color (blue gradient)."""
    normalized = max(0, min(100, humidity)) / 100.0
    # Light blue to dark blue
    r = int(135 + normalized * 120)
    g = int(206 + normalized * 49)
    b = int(250 - normalized * 170)
    return (r, g, b)

def get_rainfall_color(rainfall: float) -> Tuple[int, int, int]:
    """Map rainfall to color (green to blue)."""
    # Clamp to 0-50mm for visualization
    normalized = max(0, min(50, rainfall)) / 50.0
    # Light green to dark blue
    r = int(144 - normalized * 144)
    g = int(238 - normalized * 88)
    b = int(144 + normalized * 111)
    return (r, g, b)

def get_wind_color(wind_kph: float) -> Tuple[int, int, int]:
    """Map wind speed to color (light to dark gray)."""
    # Clamp to 0-50 km/h
    normalized = max(0, min(50, wind_kph)) / 50.0
    # Light gray to dark gray
    gray = int(200 - normalized * 150)
    return (gray, gray, gray)

# ==================== INTERPOLATION ====================

def haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Calculate distance between two points in kilometers."""
    R = 6371.0
    dlat = math.radians(lat2 - lat1)
    dlon = math.radians(lon2 - lon1)
    
    a = (
        math.sin(dlat / 2) ** 2 +
        math.cos(math.radians(lat1)) *
        math.cos(math.radians(lat2)) *
        math.sin(dlon / 2) ** 2
    )
    
    return 2 * R * math.asin(math.sqrt(a))

def interpolate_weather_value(lat: float, lon: float, points: List[Dict], 
                             value_key: str, radius_km: float = 5.0) -> Optional[float]:
    """
    Inverse Distance Weighting (IDW) interpolation for weather values.
    """
    total = 0.0
    weight_sum = 0.0
    
    for point in points:
        tlat = point["lat"]
        tlon = point["lon"]
        value = point.get(value_key)
        
        if value is None:
            continue
        
        d = haversine_km(lat, lon, tlat, tlon)
        if d > radius_km:
            continue
        
        d = max(d, 0.0001)  # Avoid division by zero
        w = 1 / (d ** 2)
        total += w * value
        weight_sum += w
    
    return total / weight_sum if weight_sum > 0 else None

def generate_spatial_points_from_village(village_name: str, weather_data: Dict, 
                                        polygon: List[Tuple[float, float]], 
                                        points_per_village: int = 8) -> List[Dict]:
    """
    Generate multiple spatial points from a village polygon for smooth blending.
    """
    points = []
    bounds = get_polygon_bounds(polygon)
    
    if not bounds:
        return points
    
    for _ in range(points_per_village):
        lat = random.uniform(bounds["min_lat"], bounds["max_lat"])
        lon = random.uniform(bounds["min_lon"], bounds["max_lon"])
        
        # Only add if inside polygon
        if point_in_polygon(lat, lon, polygon):
            points.append({
                "lat": lat,
                "lon": lon,
                "temperature": weather_data.get("temperature_c"),
                "humidity": weather_data.get("humidity"),
                "rainfall": weather_data.get("precip_mm"),
                "wind": weather_data.get("wind_kph"),
                "village": village_name
            })
    
    return points

# ==================== TILE GENERATION ====================

def pixel_to_latlon(px: int, py: int, z: int, x: int, y: int) -> Tuple[float, float]:
    """Convert pixel coordinates to lat/lon in a tile."""
    n = 2 ** z
    lon = (x * 256 + px) / (256 * n) * 360.0 - 180.0
    lat_rad = math.atan(
        math.sinh(math.pi * (1 - 2 * (y * 256 + py) / (256 * n)))
    )
    lat = math.degrees(lat_rad)
    return lat, lon

def latlon_to_tile(lat: float, lon: float, z: int) -> Tuple[int, int]:
    """Convert lat/lon to tile coordinates."""
    n = 2 ** z
    x = int((lon + 180.0) / 360.0 * n)
    lat_rad = math.radians(lat)
    y = int((1.0 - math.asinh(math.tan(lat_rad)) / math.pi) / 2.0 * n)
    return x, y

# ==================== API ENDPOINTS ====================

@app.get("/current-weather")
async def get_curr_weather(
    request: Request,
    lat: float = Query(None, description="Latitude"),
    lon: float = Query(None, description="Longitude"),
    city: str = Query(None, description="City name (optional if lat/lon given)")
):
    """Get current weather for a location (reused from your existing endpoint)."""
    if lat is not None and lon is not None:
        q = f"{lat},{lon}"
    elif city:
        q = city
    else:
        raise HTTPException(400, "Provide either city or lat/lon")
    
    if q in cache:
        return cache[q]
    
    params = {"key": API_KEY, "q": q, "aqi": "yes"}
    
    async with httpx.AsyncClient(timeout=15) as client:
        r = await client.get(C_BASE_URL, params=params)
        if r.status_code != 200:
            raise HTTPException(502, f"WeatherAPI error: {r.text}")
        
        data = r.json()
        
        if "error" in data:
            err = data["error"]
            code = err.get("code")
            message = err.get("message", "Unknown WeatherAPI error")
            raise HTTPException(429 if code == 2007 else 502, detail=message)
        
        current = data["current"]
        response = {
            "location": data["location"]["name"],
            "region": data["location"]["region"],
            "country": data["location"]["country"],
            "localtime": data["location"]["localtime"],
            "latitude": data["location"]["lat"],
            "longitude": data["location"]["lon"],
            "temperature_c": current["temp_c"],
            "humidity": current["humidity"],
            "wind_kph": current["wind_kph"],
            "precip_mm": current["precip_mm"],
        }
        
        cache[q] = response
        return response


# ==================== LOAD KML ON STARTUP ====================
@app.on_event("startup")
async def startup_load_region():
    print("⏳ Loading KML on startup...")

    region_data = parse_kml_file(REGION_KML_PATH)
    villages_data = parse_kml_file(VILLAGES_KML_PATH)

    if not region_data["region"]:
        print("❌ Region not found in KML")
        return

    WEATHER_CACHE["region_polygon"] = region_data["region"]["polygon"]
    WEATHER_CACHE["bounds"] = get_polygon_bounds(region_data["region"]["polygon"])

    for village in villages_data["villages"]:
        center = get_polygon_center(village["polygon"])
        if not center:
            continue

        weather_data = await get_weather_for_location(center[0], center[1])

        WEATHER_CACHE["villages"][village["name"]] = {
            "center": center,
            "polygon": village["polygon"],
            "weather": weather_data
        }

        WEATHER_CACHE["spatial_points"].extend(
            generate_spatial_points_from_village(
                village["name"], weather_data, village["polygon"]
            )
        )

    print(f"✅ Loaded {len(WEATHER_CACHE['villages'])} villages")

# ==================== GET HEIGHLIGHTED REGION POLYGON ====================
@app.get("/weather/region")
async def get_region_polygon():
    polygon = WEATHER_CACHE.get("region_polygon")
    if not polygon:
        return {"polygon": []}

    return {
        "polygon": polygon  # [(lat, lon), ...]
    }


@app.get("/weather/tiles/{z}/{x}/{y}.png")
async def get_weather_tile(
    z: int,
    x: int,
    y: int,
    type: str = Query("temperature", description="Weather type: temperature, humidity, rainfall, wind")
):
    """
    Generate weather visualization tile (TMS/XYZ format).
    """
    TILE_SIZE = 256
    img = Image.new("RGBA", (TILE_SIZE, TILE_SIZE))
    pixels = img.load()
    
    # Get cached data
    region_polygon = WEATHER_CACHE.get("region_polygon")
    spatial_points = WEATHER_CACHE.get("spatial_points", [])
    
    if not region_polygon or not spatial_points:
        # Return transparent tile
        buffer = BytesIO()
        img.save(buffer, format="PNG")
        buffer.seek(0)
        return Response(content=buffer.getvalue(), media_type="image/png")
    
    # Get temperature range for color mapping
    temperatures = [p.get("temperature") for p in spatial_points if p.get("temperature") is not None]
    min_temp = min(temperatures) if temperatures else 10.0
    max_temp = max(temperatures) if temperatures else 40.0
    
    # Process each pixel
    for py in range(TILE_SIZE):
        for px in range(TILE_SIZE):
            # Convert pixel to lat/lon
            lat, lon = pixel_to_latlon(px, py, z, x, y)
            
            # Check if inside region
            if not point_in_polygon(lat, lon, region_polygon):
                pixels[px, py] = (0, 0, 0, 0)  # Transparent
                continue
            
            # Interpolate weather value
            if type == "temperature":
                value = interpolate_weather_value(lat, lon, spatial_points, "temperature", radius_km=15.0)
                if value is not None:
                    color = get_temperature_color(value, min_temp, max_temp)
                else:
                    pixels[px, py] = (0, 0, 0, 0)
                    continue
            elif type == "humidity":
                value = interpolate_weather_value(lat, lon, spatial_points, "humidity", radius_km=15.0)
                if value is not None:
                    color = get_humidity_color(value)
                else:
                    pixels[px, py] = (0, 0, 0, 0)
                    continue
            elif type == "rainfall":
                value = interpolate_weather_value(lat, lon, spatial_points, "rainfall", radius_km=15.0)
                if value is not None:
                    color = get_rainfall_color(value)
                else:
                    pixels[px, py] = (0, 0, 0, 0)
                    continue
            elif type == "wind":
                value = interpolate_weather_value(lat, lon, spatial_points, "wind", radius_km=15.0)
                if value is not None:
                    color = get_wind_color(value)
                else:
                    pixels[px, py] = (0, 0, 0, 0)
                    continue
            else:
                pixels[px, py] = (0, 0, 0, 0)
                continue
            
            # Set pixel with transparency for smooth blending
            pixels[px, py] = (*color, 200)  # Alpha = 180 for smooth blending
    
    buffer = BytesIO()
    img.save(buffer, format="PNG")
    buffer.seek(0)
    
    return Response(content=buffer.getvalue(), media_type="image/png")


# ==================== GET WEATHER TILE URL ====================
@app.get("/weather/tile-url")
async def get_weather_tile_url(
    type: str = Query("temperature", description="temperature, humidity, rainfall, wind")
):
    """
    Returns tile URL template for frontend
    """
    allowed = ["temperature", "humidity", "rainfall", "wind"]
    if type not in allowed:
        raise HTTPException(400, "Invalid weather type")

    return {
        "type": type,
        "tile_url": f"http://localhost:8007/weather/tiles/{{z}}/{{x}}/{{y}}.png?type={type}",
        "opacity": 0.7
    }


@app.get("/weather/villages")
async def get_village_weather():
    """Get weather data for all loaded villages."""
    villages = WEATHER_CACHE.get("villages", {})
    
    result = []
    for name, data in villages.items():
        result.append({
            "name": name,
            "center": data["center"],
            "weather": data["weather"]
        })
    
    return {"villages": result}


@app.get("/weather/status")
async def get_weather_status():
    """Get status of loaded weather data."""
    return {
        "region_loaded": WEATHER_CACHE.get("region_polygon") is not None,
        "villages_count": len(WEATHER_CACHE.get("villages", {})),
        "spatial_points_count": len(WEATHER_CACHE.get("spatial_points", [])),
        "bounds": WEATHER_CACHE.get("bounds")
    }


@app.get("/health")
async def health():
    return {"status": "ok"}



if __name__ == "__main__":
    uvicorn.run("weather:app", host="0.0.0.0", port=8000, reload=False)
