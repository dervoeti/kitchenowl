import json
import re
import os
from collections.abc import Generator
from typing import Any, cast
from urllib.parse import urljoin, urlparse
from flask import current_app
from html_text import extract_text
from app.models.tag import Tag
from app.service.ingredient_parsing import (
    IngredientParsingResult,
    completion,
    parseIngredientsStream,
)
from app.models import Recipe, Item, Household
from app.config import SUPPORTED_LANGUAGES

LLM_MODEL = os.getenv("LLM_MODEL")
LLM_API_URL = os.getenv("LLM_API_URL")

TARGET_YIELDS = 4
STAPLE_WORDS = (
    "wasser",
    "pfeffer",
    "salz",
    "öl",
    "essig",
    "brüh",
    "zucker",
    "gewürzmischung",
    "butter",
)

_UNICODE_FRACTIONS = {
    "¼": "1/4",
    "½": "1/2",
    "¾": "3/4",
    "⅓": "1/3",
    "⅔": "2/3",
    "⅛": "1/8",
    "⅜": "3/8",
    "⅝": "5/8",
    "⅞": "7/8",
}

_LEADING_AMOUNT_RE = re.compile(
    r"^\s*(?P<amount>\d+\s+\d+/\d+|\d+/\d+|\d+(?:[.,]\d+)?)"
    r"(?:\s*(?P<sep>[-–])\s*(?P<amount2>\d+\s+\d+/\d+|\d+/\d+|\d+(?:[.,]\d+)?))?"
    r"(?P<rest>.*)$"
)


def _parse_number(raw: str) -> float:
    raw = raw.strip()
    if " " in raw and "/" in raw:
        whole, frac = raw.split(None, 1)
        num, den = frac.split("/", 1)
        return float(whole) + float(num) / float(den)
    if "/" in raw:
        num, den = raw.split("/", 1)
        return float(num) / float(den)
    return float(raw.replace(",", "."))


def _format_amount(value: float | int | None) -> str:
    if value is None:
        return ""
    fval = float(value)
    if fval <= 0:
        return ""
    rounded = round(fval, 2)
    if abs(rounded - round(rounded)) < 1e-6:
        return str(int(round(rounded)))
    if abs(rounded * 10 - round(rounded * 10)) < 1e-6:
        return f"{rounded:.1f}"
    return f"{rounded:.2f}".rstrip("0").rstrip(".")


def scale_description(description: str | None, factor: float) -> str:
    if not description:
        return ""
    text = description.strip()
    if not text or abs(factor - 1.0) < 1e-9:
        return text
    for uni, ascii_frac in _UNICODE_FRACTIONS.items():
        text = text.replace(uni, ascii_frac)
    match = _LEADING_AMOUNT_RE.match(text)
    if not match:
        return text
    try:
        scaled1 = _format_amount(_parse_number(match.group("amount")) * factor)
        if match.group("amount2"):
            scaled2 = _format_amount(_parse_number(match.group("amount2")) * factor)
            return f"{scaled1}{match.group('sep')}{scaled2}{match.group('rest')}".strip()
        return f"{scaled1}{match.group('rest')}".strip()
    except (ValueError, ZeroDivisionError):
        return text


def _find_hellofresh_recipe_obj(obj: Any, depth: int = 0) -> dict[str, Any] | None:
    if depth > 10 or not isinstance(obj, (dict, list)):
        return None
    if isinstance(obj, dict):
        if isinstance(obj.get("yields"), list) and isinstance(
            obj.get("ingredients"), list
        ):
            return obj
        for value in obj.values():
            found = _find_hellofresh_recipe_obj(value, depth + 1)
            if found:
                return found
    else:
        for item in obj:
            found = _find_hellofresh_recipe_obj(item, depth + 1)
            if found:
                return found
    return None


def parse_hellofresh_next_data(
    url: str, html: str, target_yields: int = TARGET_YIELDS
) -> tuple[str | None, list[IngredientParsingResult]] | None:
    hostname = (urlparse(url).hostname or "").lower()
    if "hellofresh." not in hostname:
        return None

    match = re.search(
        r'<script[^>]+id=["\']__NEXT_DATA__["\'][^>]*>(.*?)</script>',
        html,
        re.DOTALL | re.IGNORECASE,
    )
    if not match:
        return None

    try:
        data = json.loads(match.group(1))
    except (ValueError, TypeError):
        return None

    rec = _find_hellofresh_recipe_obj(data)
    if not rec:
        return None

    yields_list = [
        y
        for y in rec.get("yields", [])
        if isinstance(y, dict) and isinstance(y.get("ingredients"), list)
    ]
    if not yields_list:
        return None

    selected = next(
        (y for y in yields_list if y.get("yields") == target_yields), None
    )
    scale_factor = 1.0
    if not selected:
        selected = min(
            yields_list,
            key=lambda y: abs(int(y.get("yields") or 0) - target_yields),
        )
        base_yields = int(selected.get("yields") or 0)
        if base_yields > 0:
            scale_factor = target_yields / base_yields

    id_to_name: dict[str, str] = {}
    for ing in rec.get("ingredients", []):
        if isinstance(ing, dict) and ing.get("id") and ing.get("name"):
            id_to_name[str(ing["id"])] = str(ing["name"]).strip()

    parsed: list[IngredientParsingResult] = []
    for entry in selected.get("ingredients", []):
        if not isinstance(entry, dict):
            continue
        ing_id = str(entry.get("id") or "")
        name = id_to_name.get(ing_id)
        if not name:
            continue
        raw_amount = entry.get("amount")
        unit = str(entry.get("unit") or "").strip()
        if raw_amount is not None and float(raw_amount) > 0:
            amount_str = _format_amount(float(raw_amount) * scale_factor)
            description = f"{amount_str} {unit}".strip() if unit else amount_str
        else:
            description = ""
        original_text = f"{description} {name}".strip()
        parsed.append(IngredientParsingResult(original_text, name, description, False))

    title = None
    rec_name = str(rec.get("name") or "").strip()
    rec_headline = str(rec.get("headline") or "").strip()
    if rec_name:
        title = f"{rec_name} {rec_headline}".strip()[:128] if rec_headline else rec_name[:128]

    return title, parsed


def scrape_html(*args, **kwargs):
    # recipe_scrapers loads all of its scrapers on import: only do that when a
    # recipe is scraped
    from recipe_scrapers import scrape_html as recipe_scrapers_scrape_html

    return recipe_scrapers_scrape_html(*args, **kwargs)


RECIPE_SCHEMA = {
    "type": "object",
    "properties": {
        "name": {"type": "string"},
        "description": {"type": "string"},
        "time": {"type": "integer"},
        "prep_time": {"type": "integer"},
        "cook_time": {"type": "integer"},
        "yields": {"type": "integer"},
        "tags": {"type": "array", "items": {"type": "string"}},
        "items": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "name": {"type": "string"},
                    "description": {"type": "string"},
                    "optional": {"type": "boolean"},
                    "original_text": {"type": "string"},
                },
                "required": ["name", "description", "optional", "original_text"],
                "additionalProperties": False,
            },
        },
    },
    "required": [
        "name",
        "description",
        "time",
        "prep_time",
        "cook_time",
        "yields",
        "items",
    ],
    "additionalProperties": False,
}


def fixRelativeUrl(url: str, baseUrl: str) -> str:
    """
    If the URL is already absolute (i.e. includes a scheme and host), returns the unchanged URL.
    Otherwise, i.e. if the URL is relative, returns an absolute URL of the resource relative to baseUrl.
    """
    parsedUrl = urlparse(url)
    if parsedUrl.hostname:
        return url

    return urljoin(baseUrl, url)


def scrapeHTMLStream(
    url: str, html: str, household: Household
) -> Generator[dict[str, Any], None, dict[str, Any] | None]:
    from recipe_scrapers._exceptions import RecipeScrapersExceptions

    try:
        scraper = scrape_html(html, url, supported_only=False)
    except Exception:
        current_app.logger.exception("Failed to scrape HTML from %s", url)
        return None
    recipe = Recipe()
    try:
        recipe.name = scraper.title().strip()[:128]
    except (
        NotImplementedError,
        ValueError,
        TypeError,
        AttributeError,
        RecipeScrapersExceptions,
    ):
        return None  # Unsupported if title cannot be scraped
    try:
        recipe.time = int(scraper.total_time())
    except (
        NotImplementedError,
        ValueError,
        TypeError,
        AttributeError,
        RecipeScrapersExceptions,
    ):
        pass
    try:
        recipe.cook_time = int(scraper.cook_time())
    except (
        NotImplementedError,
        ValueError,
        TypeError,
        AttributeError,
        RecipeScrapersExceptions,
    ):
        pass
    try:
        recipe.prep_time = int(scraper.prep_time())
    except (
        NotImplementedError,
        ValueError,
        TypeError,
        AttributeError,
        RecipeScrapersExceptions,
    ):
        pass
    hellofresh_data = parse_hellofresh_next_data(url, html, TARGET_YIELDS)
    if hellofresh_data and hellofresh_data[0]:
        recipe.name = hellofresh_data[0]
    try:
        yields = re.search(r"\d*", scraper.yields())
        if yields and yields.group():
            recipe.yields = int(yields.group())
    except (
        NotImplementedError,
        ValueError,
        TypeError,
        AttributeError,
        RecipeScrapersExceptions,
    ):
        pass
    original_yields = recipe.yields or 0
    recipe.yields = TARGET_YIELDS
    description = ""
    try:
        description = scraper.description() + "\n\n"
    except (
        NotImplementedError,
        ValueError,
        TypeError,
        AttributeError,
        RecipeScrapersExceptions,
    ):
        pass
    try:
        description = description + scraper.instructions()
    except (
        NotImplementedError,
        ValueError,
        TypeError,
        AttributeError,
        RecipeScrapersExceptions,
    ):
        pass
    recipe.description = description
    recipe.photo = fixRelativeUrl(scraper.image(), url)
    recipe.source = url
    items = {}
    if hellofresh_data and hellofresh_data[1]:
        parsed_ingredients = hellofresh_data[1]
        scale_factor = 1.0
    else:
        # Relies on site meta data to detect language. Possible mismatch if there is a spanish recipe on a english website
        sourceLanguageCode = ""
        try:
            sourceLanguageCode = scraper.language() or ""
        except RecipeScrapersExceptions:
            pass
        parsed_ingredients = yield from parseIngredientsStream(
            scraper.ingredients(), household.language, sourceLanguageCode, household
        )
        scale_factor = (
            TARGET_YIELDS / original_yields
            if original_yields > 0 and original_yields != TARGET_YIELDS
            else 1.0
        )
    for ingredient in parsed_ingredients:
        name = ingredient.name if ingredient.name else ingredient.originalText or ""

        if any(word in name.lower() for word in STAPLE_WORDS):
            continue

        item_description = (
            scale_description(ingredient.description, scale_factor)
            if scale_factor != 1.0
            else (ingredient.description or "")
        )
        item = Item.find_by_name(household.id, name)
        if not item:
            # Auto-create new items if they don't exist
            item = Item.create_by_name(household.id, name)
        items[ingredient.originalText] = item.obj_to_dict() | {
            "description": item_description,
            "optional": ingredient.optional,
        }
    return {
        "recipe": recipe.obj_to_dict(),
        "items": items,
    }


def scrapeHTML(url: str, html: str, household: Household) -> dict[str, Any] | None:
    gen = scrapeHTMLStream(url, html, household)
    try:
        while True:
            next(gen)
    except StopIteration as e:
        return e.value


def scrapeHTMLLLMStream(
    url: str, html: str, household: Household
) -> Generator[dict[str, Any], None, dict[str, Any] | None]:
    if not LLM_MODEL:
        return None

    yield {"status": "using_ai"}

    language = SUPPORTED_LANGUAGES.get(
        household.language, "the same language as the user's messages"
    )

    existing = [e.name for e in Item.all_from_household_by_name(household.id)]
    household_tags = Tag.all_from_household(household.id)
    systemMessage = f"""
You are a recipe creator for the recipe app KitchenOwl. Create the recipe the scraped website describes and return only JSON matching this schema:
{json.dumps(RECIPE_SCHEMA)}

- name: the recipe title
- description: markdown, a short introduction followed by a numbered list of preparation steps. It supports following additional markdown: ingredient pills allow you to reference ingredients from inside your recipes' description and automatically add amounts to it. It's case-insensitive and uses underscores for spaces. `@ingredient_name` You can also override the item description for that text occurrence by using curly braces: `@ingredient_name{{300g}}`
- time, prep_time, cook_time: minutes (time is the total time)
- yields: always {TARGET_YIELDS} (scale all ingredient amounts to {TARGET_YIELDS} servings)
- tags: optional, a list of tags for the recipe from the following list: {", ".join(tag.name for tag in household_tags)}
- items: the ingredients. name is the singular ingredient name without amounts, description is the amount and unit (e.g. "200 g" or "2"), optional is true only for garnishes or optional extras, original_text is the original text of the ingredient as scraped from the website
- If an ingredient matches one of the existing ingredients, use the existing name exactly. Existing ingredients: {json.dumps(existing, ensure_ascii=False)}
- Write all ingredients in {language} keep the original description and steps in the source language

Return only JSON and nothing else.
"""

    text = extract_text(html)
    if not text.strip():
        return None

    messages = [
        {
            "role": "system",
            "content": systemMessage,
        },
        {
            "role": "user",
            "content": text,
        },
    ]

    try:
        response = completion(
            model=cast(str, LLM_MODEL),
            api_base=LLM_API_URL,
            messages=messages,
            response_format={
                "type": "json_schema",
                "json_schema": {
                    "name": "recipe",
                    "strict": True,
                    "schema": RECIPE_SCHEMA,
                },
            },
            drop_params=True,
        )

        content = response.choices[0].message.content
        # tolerate providers that ignore response_format and wrap the JSON in text or code fences
        data = json.loads(content[content.find("{") : content.rfind("}") + 1])
    except Exception:
        current_app.logger.exception("LLM recipe scraping failed")
        return None

    tags = []
    for tag in data.get("tags") or []:
        t = Tag.find_by_name(household.id, tag)
        if t:
            tags.append(t.obj_to_dict())

    items: dict[str, dict[str, Any]] = {}
    for ingredient in data.get("items") or []:
        name = str(ingredient.get("name") or "").strip()[:128]
        if not name or (ingredient.get("original_text") or name) in items:
            continue
        item = Item.find_by_name(household.id, name)
        items[ingredient.get("original_text") or name] = (
            item.obj_to_dict() if item else {"name": name}
        ) | {
            "description": str(ingredient.get("description") or ""),
            "optional": bool(ingredient.get("optional")),
        }

    return {
        "recipe": {
            "name": str(data.get("name") or "").strip()[:128],
            "description": str(data.get("description") or ""),
            "time": int(data.get("time") or 0),
            "prep_time": int(data.get("prep_time") or 0),
            "cook_time": int(data.get("cook_time") or 0),
            "yields": TARGET_YIELDS,
            "tags": tags,
            "items": list(items.values()),
        }
        | {
            "id": None,
            "public": False,
            "source": url,
        },
        "items": items,
    }


def scrapeHTMLLLM(url: str, html: str, household: Household) -> dict | None:
    gen = scrapeHTMLLLMStream(url, html, household)
    try:
        while True:
            next(gen)
    except StopIteration as e:
        return e.value
