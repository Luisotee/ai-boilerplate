import ast
import asyncio
import math

import pint
import wikipediaapi
from pydantic_ai import RunContext

from ...config import settings
from ...locale import t
from ...logger import logger
from ..core import AgentDeps, agent

# Wikimedia throttles generic placeholder user agents (HTTP 429, which wikipediaapi then
# fails to parse), so identify the bot and point to the project, per their API etiquette.
_REPO_URL = "https://github.com/Luisotee/ai-boilerplate"

# Bounds for the calculator: the worker is shared, so a model-supplied expression
# must not be able to burn CPU or memory (deep trees, 10**10**10, big ints).
_MAX_EXPRESSION_CHARS = 200
_MAX_AST_NODES = 100
_MAX_EXPONENT = 100
_MAX_RESULT_BITS = 1024

#: A Wikipedia lookup that hangs must not hold this tool's caller forever; the
#: tool answers like any failed lookup when the executor call overruns.
_WIKIPEDIA_TIMEOUT_SECONDS = 15

#: Unit strings are model-supplied and pint parses them (there is no internal
#: time limit), so bound both the length and the parse time.
_MAX_UNIT_CHARS = 64
_UNIT_TIMEOUT_SECONDS = 2

_BIN_OPS = {
    ast.Add: lambda a, b: a + b,
    ast.Sub: lambda a, b: a - b,
    ast.Mult: lambda a, b: a * b,
    ast.Div: lambda a, b: a / b,
    ast.FloorDiv: lambda a, b: a // b,
    ast.Mod: lambda a, b: a % b,
}
_UNARY_OPS = {
    ast.UAdd: lambda a: +a,
    ast.USub: lambda a: -a,
}


class _UnsafeExpression(ValueError):
    """The expression is outside the calculator's allowed grammar or bounds."""


def _check_result(value: float | int) -> float | int:
    """Reject a result too large to represent or too long to format."""
    if isinstance(value, int):
        if value.bit_length() > _MAX_RESULT_BITS:
            raise _UnsafeExpression("result too large")
    elif not math.isfinite(value) or abs(value) > 1e308:
        raise _UnsafeExpression("result out of range")
    return value


def _eval_node(node: ast.AST, depth: int) -> float | int:
    if depth > _MAX_AST_NODES:
        raise _UnsafeExpression("expression too deep")
    if isinstance(node, ast.Expression):
        return _eval_node(node.body, depth + 1)
    if isinstance(node, ast.Constant):
        if isinstance(node.value, bool) or not isinstance(node.value, (int, float)):
            raise _UnsafeExpression("only numbers are allowed")
        return _check_result(node.value)
    if isinstance(node, ast.UnaryOp) and type(node.op) in _UNARY_OPS:
        return _check_result(_UNARY_OPS[type(node.op)](_eval_node(node.operand, depth + 1)))
    if isinstance(node, ast.BinOp):
        left = _eval_node(node.left, depth + 1)
        right = _eval_node(node.right, depth + 1)
        if isinstance(node.op, ast.Pow):
            # Bound the exponent (and so the work) before evaluating: 10**10**10
            # would otherwise allocate until the worker dies.
            if abs(right) > _MAX_EXPONENT:
                raise _UnsafeExpression("exponent too large")
            try:
                return _check_result(left**right)
            except OverflowError as exc:
                raise _UnsafeExpression("result out of range") from exc
        op = _BIN_OPS.get(type(node.op))
        if op is None:
            raise _UnsafeExpression("operator not allowed")
        try:
            return _check_result(op(left, right))
        except ZeroDivisionError as exc:
            raise _UnsafeExpression("division by zero") from exc
    raise _UnsafeExpression("expression not allowed")


def _safe_eval(expression: str) -> float | int:
    """Evaluate a numeric expression with no names, calls or unbounded work."""
    if len(expression) > _MAX_EXPRESSION_CHARS:
        raise _UnsafeExpression("expression too long")
    try:
        tree = ast.parse(expression, mode="eval")
    except SyntaxError as exc:
        raise _UnsafeExpression("invalid syntax") from exc
    if sum(1 for _ in ast.walk(tree)) > _MAX_AST_NODES:
        raise _UnsafeExpression("expression too complex")
    return _eval_node(tree, 0)


def _wikipedia_user_agent() -> str:
    name = "".join(c for c in settings.bot_name if c.isalnum()) or "Bot"
    return f"{name}/1.0 (+{_REPO_URL})"


# Unit registry for conversions (created once at module load)
ureg = pint.UnitRegistry()

#: 16-point compass, clockwise from north.
_COMPASS = (
    "N",
    "NNE",
    "NE",
    "ENE",
    "E",
    "ESE",
    "SE",
    "SSE",
    "S",
    "SSW",
    "SW",
    "WSW",
    "W",
    "WNW",
    "NW",
    "NNW",
)


def _wind_direction(degrees: float | None) -> str:
    """Compass name for a wind bearing, localized (empty when unknown)."""
    if degrees is None:
        return ""
    try:
        index = round(float(degrees) / 22.5) % 16
    except (TypeError, ValueError):
        return ""
    return t(f"weather.wind.{_COMPASS[index]}")


@agent.tool
async def calculate(ctx: RunContext[AgentDeps], expression: str) -> str:
    """
    Evaluate a mathematical expression.

    Use this tool for calculations, percentages, formulas, and basic math.

    Examples:
    - "47.80 * 0.15" for 15% of $47.80
    - "(5 + 3) * 2" for arithmetic
    - "100 / 4" for division

    Args:
        ctx: Run context (unused but required by decorator)
        expression: Math expression to evaluate (e.g., "2 + 2", "15 * 0.15")
    """
    logger.info("=" * 80)
    logger.info("🧮 TOOL CALLED: calculate")
    logger.info(f"   Expression: '{expression}'")
    logger.info("=" * 80)

    try:
        result = _safe_eval(expression)

        logger.info(f"Calculation result: {result}")
        logger.info("=" * 80)
        logger.info("✅ TOOL RETURNING: calculate")
        logger.info(f"   Result: {result}")
        logger.info("=" * 80)

        return f"{expression} = {result}"
    except Exception as e:
        logger.error(f"Calculation failed: {str(e)}")
        logger.info("=" * 80)
        logger.info("❌ TOOL ERROR: calculate")
        logger.info(f"   Error: {str(e)}")
        logger.info("=" * 80)
        return "Could not calculate that expression. Check the syntax and try again."


@agent.tool
async def get_weather(ctx: RunContext[AgentDeps], city: str) -> str:
    """
    Get current weather for a city.

    Use this tool when the user asks about weather conditions in a specific location.

    Args:
        ctx: Run context with HTTP client
        city: City name (e.g., "Berlin", "New York", "Tokyo")
    """
    logger.info("=" * 80)
    logger.info("🌤️ TOOL CALLED: get_weather")
    logger.info(f"   City: '{city}'")
    logger.info("=" * 80)

    if not ctx.deps.http_client:
        return "HTTP client not available."

    try:
        # Step 1: Geocode city name to coordinates
        # Query values go through ``params`` (httpx encodes them): a city name must
        # never become part of the URL, where ``&count=0`` or worse could be injected.
        geo_resp = await ctx.deps.http_client.get(
            "https://geocoding-api.open-meteo.com/v1/search",
            params={"name": city, "count": 1},
            timeout=10.0,
        )
        geo_data = geo_resp.json()

        if not geo_data.get("results"):
            logger.info(f"City '{city}' not found")
            return f"City '{city}' not found."

        location = geo_data["results"][0]
        lat, lon = location["latitude"], location["longitude"]
        city_name = location.get("name", city)
        country = location.get("country", "")

        logger.info(f"Geocoded to: {city_name}, {country} ({lat}, {lon})")

        # Step 2: Get current weather
        weather_resp = await ctx.deps.http_client.get(
            "https://api.open-meteo.com/v1/forecast",
            params={
                "latitude": lat,
                "longitude": lon,
                "current": "temperature_2m,relative_humidity_2m,weather_code,"
                "wind_speed_10m,wind_direction_10m",
            },
            timeout=10.0,
        )
        weather_data = weather_resp.json()

        current = weather_data["current"]
        temp = current["temperature_2m"]
        humidity = current["relative_humidity_2m"]
        wind = current["wind_speed_10m"]
        wind_direction = _wind_direction(current.get("wind_direction_10m"))
        code = current["weather_code"]

        # Weather code to description
        conditions = {
            0: "Clear sky",
            1: "Mainly clear",
            2: "Partly cloudy",
            3: "Overcast",
            45: "Foggy",
            48: "Depositing rime fog",
            51: "Light drizzle",
            53: "Moderate drizzle",
            55: "Dense drizzle",
            61: "Slight rain",
            63: "Moderate rain",
            65: "Heavy rain",
            71: "Slight snow",
            73: "Moderate snow",
            75: "Heavy snow",
            80: "Slight rain showers",
            81: "Moderate rain showers",
            82: "Violent rain showers",
            95: "Thunderstorm",
            96: "Thunderstorm with slight hail",
            99: "Thunderstorm with heavy hail",
        }
        condition = (
            t(f"weather.code.{code}") if code in conditions else conditions.get(code, "Unknown")
        )

        result = (
            f"**{city_name}, {country}**\n"
            f"Temperature: {temp}°C\n"
            f"Wind: {wind} km/h {wind_direction}\n"
            f"Humidity: {humidity}%\n"
            f"Conditions: {condition}"
        )

        logger.info(f"Weather retrieved: {temp}°C, {condition}")
        logger.info("=" * 80)
        logger.info("✅ TOOL RETURNING: get_weather")
        logger.info("=" * 80)

        return result

    except Exception as e:
        logger.error(f"Weather lookup failed: {str(e)}", exc_info=True)
        logger.info("=" * 80)
        logger.info("❌ TOOL ERROR: get_weather")
        logger.info(f"   Error: {str(e)}")
        logger.info("=" * 80)
        return "Could not get the weather right now. Please try again."


@agent.tool
async def wikipedia_lookup(ctx: RunContext[AgentDeps], topic: str) -> str:
    """
    Look up a topic on Wikipedia.

    Use for factual information, definitions, historical facts, and biographies.

    Do NOT use for:
    - Current events or recent news (use web_search instead)
    - Opinions or predictions
    - Real-time information

    Args:
        ctx: Run context (unused but required by decorator)
        topic: The topic to look up (e.g., "Albert Einstein", "Python programming")
    """
    logger.info("=" * 80)
    logger.info("📖 TOOL CALLED: wikipedia_lookup")
    logger.info(f"   Topic: '{topic}'")
    logger.info("=" * 80)

    try:
        # Run sync wikipedia-api in executor
        def _lookup():
            wiki = wikipediaapi.Wikipedia(
                user_agent=_wikipedia_user_agent(),
                language="en",
            )
            page = wiki.page(topic)
            if not page.exists():
                return None
            # Return first ~1500 chars of summary
            summary = page.summary[:1500]
            if len(page.summary) > 1500:
                summary += "..."
            return {
                "title": page.title,
                "summary": summary,
                "url": page.fullurl,
            }

        result = await asyncio.wait_for(
            asyncio.get_running_loop().run_in_executor(None, _lookup),
            timeout=_WIKIPEDIA_TIMEOUT_SECONDS,
        )

        if not result:
            logger.info(f"No Wikipedia article found for: {topic}")
            return f"No Wikipedia article found for: {topic}"

        formatted = f"**{result['title']}**\n\n{result['summary']}\n\nSource: {result['url']}"

        logger.info(f"Wikipedia article found: {result['title']}")
        logger.info("=" * 80)
        logger.info("✅ TOOL RETURNING: wikipedia_lookup")
        logger.info(f"   Returning {len(formatted)} characters to agent")
        logger.info("=" * 80)

        return formatted

    except TimeoutError:
        logger.warning(f"Wikipedia lookup timed out after {_WIKIPEDIA_TIMEOUT_SECONDS:.0f}s")
        return "Wikipedia lookup failed. Please try again."
    except Exception as e:
        logger.error(f"Wikipedia lookup failed: {str(e)}", exc_info=True)
        logger.info("=" * 80)
        logger.info("❌ TOOL ERROR: wikipedia_lookup")
        logger.info(f"   Error: {str(e)}")
        logger.info("=" * 80)
        return "Wikipedia lookup failed. Please try again."


@agent.tool
async def convert_units(
    ctx: RunContext[AgentDeps],
    value: float,
    from_unit: str,
    to_unit: str,
) -> str:
    """
    Convert a value from one unit to another.

    Supports many unit types:
    - Length: m, km, ft, mi, in, cm, mm, yard
    - Weight: kg, lb, oz, g, ton
    - Temperature: celsius, fahrenheit, kelvin
    - Volume: L, gal, ml, cup, pint, quart
    - Speed: m/s, km/h, mph, knot
    - Time: s, min, h, day, week
    - Area: m², ft², acre, hectare
    - And many more

    Args:
        ctx: Run context (unused but required by decorator)
        value: The numeric value to convert
        from_unit: Source unit (e.g., "km", "lb", "celsius")
        to_unit: Target unit (e.g., "miles", "kg", "fahrenheit")
    """
    logger.info("=" * 80)
    logger.info("🔄 TOOL CALLED: convert_units")
    logger.info(f"   Value: {value} {from_unit} -> {to_unit}")
    logger.info("=" * 80)

    if len(from_unit) > _MAX_UNIT_CHARS or len(to_unit) > _MAX_UNIT_CHARS:
        error_msg = "Unknown unit: the unit name is too long."
        logger.error(error_msg)
        return error_msg

    try:
        # Run sync pint in executor (it's CPU-bound parsing)
        def _convert():
            quantity = value * ureg(from_unit)
            converted = quantity.to(to_unit)
            return f"{value} {from_unit} = {converted.magnitude:.4g} {to_unit}"

        result = await asyncio.wait_for(
            asyncio.get_running_loop().run_in_executor(None, _convert),
            timeout=_UNIT_TIMEOUT_SECONDS,
        )

        logger.info(f"Conversion result: {result}")
        logger.info("=" * 80)
        logger.info("✅ TOOL RETURNING: convert_units")
        logger.info("=" * 80)

        return result

    except pint.errors.DimensionalityError:
        error_msg = f"Cannot convert {from_unit} to {to_unit} - incompatible unit types"
        logger.error(error_msg)
        return error_msg
    except pint.errors.UndefinedUnitError:
        error_msg = f"Unknown unit in '{from_unit}' or '{to_unit}'."
        logger.error(error_msg)
        return error_msg
    except TimeoutError:
        error_msg = f"Converting {from_unit} to {to_unit} took too long."
        logger.error(error_msg)
        return error_msg
    except Exception as e:
        logger.error(f"Conversion failed: {str(e)}", exc_info=True)
        logger.info("=" * 80)
        logger.info("❌ TOOL ERROR: convert_units")
        logger.info(f"   Error: {str(e)}")
        logger.info("=" * 80)
        return "Conversion failed. Please try again."
