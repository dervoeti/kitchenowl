from types import SimpleNamespace

from recipe_scrapers._exceptions import ElementNotFoundInHtml

from app.service import recipe_public_scraping


class _Scraper:
    def title(self):
        return "Plum cake"

    def total_time(self):
        return 60

    def cook_time(self):
        return 40

    def prep_time(self):
        return 20

    def yields(self):
        raise ElementNotFoundInHtml("yields")

    def description(self):
        return "A cake"

    def instructions(self):
        return "Bake it"

    def image(self):
        return "https://example.com/cake.jpg"

    def language(self):
        return "en"

    def ingredients(self):
        return []


def test_scrape_keeps_recipe_when_optional_field_is_missing(monkeypatch):
    monkeypatch.setattr(recipe_public_scraping, "scrape_html", lambda *a, **k: _Scraper())

    result = recipe_public_scraping.scrapeHTML(
        "https://example.com/cake", "<html></html>", SimpleNamespace(language="en", id=1)
    )

    assert result["recipe"]["name"] == "Plum cake"
    assert result["recipe"]["description"] == "A cake\n\nBake it"


def test_scrape_skips_staples_and_autocreates_items(monkeypatch):
    class CustomScraper(_Scraper):
        def ingredients(self):
            return ["100g Mehl", "1 Prise Salz", "200ml Wasser", "2 Eier"]

    created_items = []

    class FakeItem:
        def __init__(self, name):
            self.name = name
            self.id = 99

        def obj_to_dict(self):
            return {"id": self.id, "name": self.name}

    def fake_parse_ingredients_stream(*args, **kwargs):
        from app.service.ingredient_parsing import IngredientParsingResult

        r1 = IngredientParsingResult("100g Mehl", "Mehl", "100g", False)
        r2 = IngredientParsingResult("1 Prise Salz", "Salz", "1 Prise", True)
        r3 = IngredientParsingResult("200ml Wasser", "Wasser", "200ml", False)
        r4 = IngredientParsingResult("2 Eier", "Eier", "2", False)

        if False:
            yield
        return [r1, r2, r3, r4]

    monkeypatch.setattr(recipe_public_scraping, "scrape_html", lambda *a, **k: CustomScraper())
    monkeypatch.setattr(recipe_public_scraping, "parseIngredientsStream", fake_parse_ingredients_stream)
    monkeypatch.setattr(recipe_public_scraping.Item, "find_by_name", lambda hid, name: None)
    monkeypatch.setattr(
        recipe_public_scraping.Item,
        "create_by_name",
        lambda hid, name: (created_items.append(name), FakeItem(name))[1],
    )

    result = recipe_public_scraping.scrapeHTML(
        "https://example.com/cake", "<html></html>", SimpleNamespace(language="de", id=1)
    )

    assert "1 Prise Salz" not in result["items"]
    assert "200ml Wasser" not in result["items"]
    assert "100g Mehl" in result["items"]
    assert "2 Eier" in result["items"]
    assert result["recipe"]["yields"] == 4
    assert created_items == ["Mehl", "Eier"]


def test_scale_description_handles_numbers_fractions_and_ranges():
    assert recipe_public_scraping.scale_description("150 g", 2) == "300 g"
    assert recipe_public_scraping.scale_description("1/2", 2) == "1"
    assert recipe_public_scraping.scale_description("½ Stück", 2) == "1 Stück"
    assert recipe_public_scraping.scale_description("1,5 EL", 2) == "3 EL"
    assert recipe_public_scraping.scale_description("1-2 Zehen", 2) == "2-4 Zehen"
    assert recipe_public_scraping.scale_description("nach Geschmack", 2) == "nach Geschmack"


def test_scrape_scales_non_hellofresh_recipe_to_four_servings(monkeypatch):
    class TwoServingScraper(_Scraper):
        def yields(self):
            return "2 servings"

        def ingredients(self):
            return ["200 g Reis", "1/2 Limette"]

    class FakeItem:
        def __init__(self, name):
            self.name = name
            self.id = 10

        def obj_to_dict(self):
            return {"id": self.id, "name": self.name}

    def fake_parse(*args, **kwargs):
        from app.service.ingredient_parsing import IngredientParsingResult

        if False:
            yield
        return [
            IngredientParsingResult("200 g Reis", "Reis", "200 g", False),
            IngredientParsingResult("1/2 Limette", "Limette", "1/2", False),
        ]

    monkeypatch.setattr(recipe_public_scraping, "scrape_html", lambda *a, **k: TwoServingScraper())
    monkeypatch.setattr(recipe_public_scraping, "parseIngredientsStream", fake_parse)
    monkeypatch.setattr(recipe_public_scraping.Item, "find_by_name", lambda hid, name: FakeItem(name))

    result = recipe_public_scraping.scrapeHTML(
        "https://example.com/bowl", "<html></html>", SimpleNamespace(language="de", id=1)
    )

    assert result["recipe"]["yields"] == 4
    assert result["items"]["200 g Reis"]["description"] == "400 g"
    assert result["items"]["1/2 Limette"]["description"] == "1"


def test_scrape_hellofresh_uses_next_data_for_four_servings(monkeypatch):
    import json

    next_data = {
        "props": {
            "pageProps": {
                "ssrPayload": {
                    "recipe": {
                        "name": "Mexikanische Grillkäse-Bowl",
                        "headline": "dazu Mais-Tomaten-Salat",
                        "ingredients": [
                            {"id": "1", "name": "Grillkäse"},
                            {"id": "2", "name": "Mais"},
                            {"id": "3", "name": "Petersilie glatt/Schnittlauch"},
                            {"id": "4", "name": "Salz"},
                        ],
                        "yields": [
                            {
                                "yields": 2,
                                "ingredients": [
                                    {"id": "1", "amount": 200, "unit": "g"},
                                    {"id": "2", "amount": 140, "unit": "g"},
                                    {"id": "3", "amount": 5, "unit": "g"},
                                    {"id": "4", "amount": 0, "unit": "nach Geschmack"},
                                ],
                            },
                            {
                                "yields": 4,
                                "ingredients": [
                                    {"id": "1", "amount": 400, "unit": "g"},
                                    {"id": "2", "amount": 285, "unit": "g"},
                                    {"id": "3", "amount": 10, "unit": "g"},
                                    {"id": "4", "amount": 0, "unit": "nach Geschmack"},
                                ],
                            },
                        ],
                    }
                }
            }
        }
    }
    html = f'<html><script id="__NEXT_DATA__" type="application/json">{json.dumps(next_data)}</script></html>'

    class FakeItem:
        def __init__(self, name):
            self.name = name
            self.id = 42

        def obj_to_dict(self):
            return {"id": self.id, "name": self.name}

    class HFScraper(_Scraper):
        def title(self):
            return "Polluted title with CO2 badge"

        def yields(self):
            return "2 servings"

    monkeypatch.setattr(recipe_public_scraping, "scrape_html", lambda *a, **k: HFScraper())
    monkeypatch.setattr(
        recipe_public_scraping,
        "parseIngredientsStream",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("should not call parseIngredientsStream")),
    )
    monkeypatch.setattr(recipe_public_scraping.Item, "find_by_name", lambda hid, name: None)
    monkeypatch.setattr(recipe_public_scraping.Item, "create_by_name", lambda hid, name: FakeItem(name))

    result = recipe_public_scraping.scrapeHTML(
        "https://www.hellofresh.de/recipes/test-123",
        html,
        SimpleNamespace(language="de", id=1),
    )

    assert result["recipe"]["yields"] == 4
    assert result["recipe"]["name"] == "Mexikanische Grillkäse-Bowl dazu Mais-Tomaten-Salat"
    assert result["items"]["400 g Grillkäse"]["description"] == "400 g"
    assert result["items"]["285 g Mais"]["name"] == "Mais"
    assert result["items"]["285 g Mais"]["description"] == "285 g"
    assert result["items"]["10 g Petersilie glatt/Schnittlauch"]["name"] == "Petersilie glatt/Schnittlauch"
    assert all("Salz" not in k for k in result["items"])

