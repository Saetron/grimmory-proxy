import json

import httpx
import pytest

from app.services.metadata_providers import GoogleBooksProvider, OpenLibraryProvider


def test_openlibrary_supports_url():
    prov = OpenLibraryProvider()
    assert prov.supports_url("https://openlibrary.org/works/OL893414W/Dune")
    assert prov.supports_url("https://openlibrary.org/books/OL48154015M/Dune")
    assert prov.supports_url("https://openlibrary.org/isbn/9780441172719")
    assert prov.supports_url("openlibrary:OL893414W")
    assert prov.supports_url("openlibrary:OL48154015M")
    assert prov.supports_url("openlibrary:978-0-441-17271-9")
    assert not prov.supports_url("https://example.com/works/OL893414W")


@pytest.mark.asyncio
async def test_openlibrary_search_title_and_isbn_filters_noise_and_normalizes_language():
    requests_seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests_seen.append(request)
        if request.url.path == "/search.json":
            return httpx.Response(
                200,
                json={
                    "docs": [
                        {
                            "key": "/works/OL893414W",
                            "title": "Dune",
                            "author_name": ["Frank Herbert"],
                            "publisher": ["Ace Books"],
                            "first_publish_year": 1965,
                            "isbn": ["0441172717", "9780441172719"],
                            "language": ["spa", "eng", "fre"],
                            "subject": [
                                "Science fiction",
                                "Fiction",
                                "Ecology",
                                "Accessible book",
                                "nyt:mass-market-monthly=2021-11-07",
                                "award:hugo_award=1966",
                                "OverDrive",
                                "Large type books",
                            ],
                        }
                    ]
                },
            )
        return httpx.Response(404)

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as client:
        prov = OpenLibraryProvider(http_client=client, min_request_interval=0.0)
        res = await prov.search("Dune", target_type="book", limit=5)
        assert len(res) == 1
        c = res[0]
        assert c.provider == "openlibrary"
        assert c.external_id == "OL893414W"
        assert c.url == "https://openlibrary.org/works/OL893414W"
        assert c.authors == ["Frank Herbert"]
        assert c.publisher == "Ace Books"
        assert c.language == "en"
        assert c.isbn == "9780441172719"
        assert c.published_date == "1965"
        assert "Science Fiction" in c.genres
        assert "Fiction" in c.genres
        assert "Ecology" in c.tags
        assert all(bad not in c.tags for bad in ("Accessible book", "OverDrive", "Large type books"))
        assert requests_seen[0].url.params.get("q") == "Dune"

        isbn_res = await prov.search("978-0-441-17271-9", target_type="book", limit=5)
        assert len(isbn_res) == 1
        assert isbn_res[0].confidence == 0.98
        assert requests_seen[1].url.params.get("isbn") == "9780441172719"


@pytest.mark.asyncio
async def test_openlibrary_fetch_by_url_resolves_work_authors_and_edition():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/isbn/9780441172719.json":
            return httpx.Response(
                200,
                json={
                    "title": "Dune",
                    "publishers": ["Ace"],
                    "publish_date": "1990-09-01",
                    "isbn_13": ["9780441172719"],
                    "languages": [{"key": "/languages/eng"}],
                    "works": [{"key": "/works/OL893414W"}],
                },
            )
        if request.url.path == "/works/OL893414W.json":
            return httpx.Response(
                200,
                json={
                    "title": "Dune",
                    "description": {"type": "/type/text", "value": "Set on the desert planet <b>Arrakis</b>."},
                    "subjects": ["Science fiction", "Desert ecology"],
                    "authors": [{"author": {"key": "/authors/OL79034A"}}],
                },
            )
        if request.url.path == "/authors/OL79034A.json":
            return httpx.Response(200, json={"name": "Frank Herbert"})
        return httpx.Response(404)

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as client:
        prov = OpenLibraryProvider(http_client=client, min_request_interval=0.0)
        cand = await prov.fetch_by_url("https://openlibrary.org/isbn/9780441172719", target_type="book")
        assert cand is not None
        assert cand.external_id == "OL893414W"
        assert cand.authors == ["Frank Herbert"]
        assert cand.publisher == "Ace"
        assert cand.language == "en"
        assert cand.isbn == "9780441172719"
        assert cand.published_date == "1990-09-01"
        assert cand.description == "Set on the desert planet Arrakis."
        assert "Science Fiction" in cand.genres
        assert "Desert ecology" in cand.tags


def test_googlebooks_supports_url():
    prov = GoogleBooksProvider()
    assert prov.supports_url("https://books.google.com/books?id=B1hSG45JCX4C&printsec=frontcover")
    assert prov.supports_url("https://books.google.de/books?id=B1hSG45JCX4C")
    assert prov.supports_url("https://www.google.com/books/edition/Dune/B1hSG45JCX4C")
    assert prov.supports_url("https://www.googleapis.com/books/v1/volumes/B1hSG45JCX4C")
    assert prov.supports_url("googlebooks:B1hSG45JCX4C")
    assert not prov.supports_url("https://example.com/books?id=123")


@pytest.mark.asyncio
async def test_googlebooks_search_api_key_categories_and_rate_limit():
    seen_urls = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_urls.append(str(request.url))
        if request.url.params.get("q") == "ratelimit":
            return httpx.Response(429, json={"error": {"message": "Quota exceeded"}})
        if request.url.path == "/books/v1/volumes/B1hSG45JCX4C":
            return httpx.Response(
                200,
                json={
                    "id": "B1hSG45JCX4C",
                    "volumeInfo": {
                        "title": "Dune",
                        "subtitle": "50th Anniversary Edition",
                        "authors": ["Frank Herbert"],
                        "publisher": "Ace",
                        "publishedDate": "2015-05-26",
                        "description": "<p>Epic sci-fi classic.</p>",
                        "language": "en",
                        "maturityRating": "MATURE",
                        "categories": ["Fiction / Science Fiction / Space Opera", "Fiction / General"],
                        "industryIdentifiers": [
                            {"type": "ISBN_10", "identifier": "0441172717"},
                            {"type": "ISBN_13", "identifier": "9780441172719"},
                        ],
                        "infoLink": "https://books.google.com/books?id=B1hSG45JCX4C",
                    },
                },
            )
        return httpx.Response(
            200,
            json={
                "items": [
                    {
                        "id": "B1hSG45JCX4C",
                        "volumeInfo": {
                            "title": "Dune",
                            "authors": ["Frank Herbert"],
                            "publisher": "Ace",
                            "publishedDate": "2015-05-26",
                            "description": "<p>Epic sci-fi classic.</p>",
                            "language": "en",
                            "maturityRating": "MATURE",
                            "categories": ["Fiction / Science Fiction / Space Opera"],
                            "industryIdentifiers": [
                                {"type": "ISBN_13", "identifier": "9780441172719"},
                            ],
                        },
                    }
                ]
            },
        )

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as client:
        prov = GoogleBooksProvider(api_key="test-gb-key", http_client=client, min_request_interval=0.0)
        res = await prov.search("Dune", target_type="book", limit=5)
        assert len(res) == 1
        assert "key=test-gb-key" in seen_urls[0]
        c = res[0]
        assert c.provider == "googlebooks"
        assert c.external_id == "B1hSG45JCX4C"
        assert c.isbn == "9780441172719"
        assert c.content_rating == "ADULT"
        assert c.age_rating == 18
        assert "Fiction" in c.genres
        assert "Science Fiction" in c.tags
        assert "Space Opera" in c.tags
        assert c.description == "Epic sci-fi classic."

        isbn_res = await prov.search("978-0-441-17271-9", target_type="book", limit=5)
        assert len(isbn_res) == 1
        assert isbn_res[0].confidence == 0.98
        assert "isbn%3A9780441172719" in seen_urls[1] or "isbn:9780441172719" in seen_urls[1]

        fetched = await prov.fetch_by_url("https://books.google.de/books?id=B1hSG45JCX4C")
        assert fetched is not None
        assert fetched.title == "Dune: 50th Anniversary Edition"
        assert fetched.confidence == 1.0

        with pytest.raises(RuntimeError, match="429"):
            await prov.search("ratelimit", target_type="book", limit=5)


def test_mangapassion_supports_url():
    from app.services.metadata_providers import MangaPassionProvider

    prov = MangaPassionProvider()
    assert prov.supports_url("https://www.manga-passion.de/editions/87")
    assert prov.supports_url("https://www.manga-passion.de/volumes/1242")
    assert prov.supports_url("https://api.manga-passion.de/editions/87")
    assert prov.supports_url("mangapassion:edition:87")
    assert prov.supports_url("mangapassion:87")
    assert prov.supports_url("mangapassion:volume:1242")
    assert not prov.supports_url("https://example.com/editions/87")


@pytest.mark.asyncio
async def test_mangapassion_search_volume_omnibus_and_fetch_by_url():
    from app.services.metadata_providers import MangaPassionProvider

    sample_edition = {
        "id": 87,
        "title": "One Piece",
        "language": 0,
        "numVolumes": 113,
        "ageRating": 12,
        "description": "<p>Ruffy will König der Piraten werden.</p>",
        "publishers": [{"id": 13, "name": "Carlsen Manga!"}],
        "sources": [
            {
                "id": 87,
                "romaji": "One Piece",
                "title": "ワンピース",
                "type": 0,
                "contributors": [
                    {"contributor": {"id": 109, "name": "Eiichiro Oda"}, "role": 0},
                    {"contributor": {"id": 109, "name": "Eiichiro Oda"}, "role": 1},
                ],
                "tags": [
                    {"id": 47, "type": 0, "name": "Shounen"},
                    {"id": 48, "type": 1, "name": "Action"},
                    {"id": 49, "type": 1, "name": "Adventure"},
                    {"id": 329, "type": 4, "name": "Vollfarbe"},
                    {"id": 99, "type": 3, "name": "Postkarte"},
                    {"id": 337, "type": 2, "name": "Carlsen"},
                ],
            }
        ],
    }
    sample_volumes = [
        {
            "id": 1242,
            "number": 1,
            "lastNumber": 3,
            "title": "Das Abenteuer beginnt",
            "date": "2999-12-31T00:00:00+00:00",
            "isbn13": "978-3-551-74581-1",
            "description": "Monkey D. Ruffy isst die Gum-Gum-Frucht.",
        }
    ]
    sample_full_vol = {
        **sample_volumes[0],
        "edition": sample_edition,
    }

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/editions":
            return httpx.Response(200, json=[sample_edition])
        if request.url.path == "/editions/87":
            return httpx.Response(200, json=sample_edition)
        if request.url.path == "/editions/87/volumes":
            return httpx.Response(200, json=sample_volumes)
        if request.url.path == "/volumes/1242":
            return httpx.Response(200, json=sample_full_vol)
        return httpx.Response(404)

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as client:
        prov = MangaPassionProvider(http_client=client, min_request_interval=0.0)

        ser_res = await prov.search("One Piece", target_type="series", limit=5)
        assert len(ser_res) == 1
        s = ser_res[0]
        assert s.provider == "mangapassion"
        assert s.external_id == "edition:87"
        assert s.url == "https://www.manga-passion.de/editions/87"
        assert s.language == "de"
        assert s.publisher == "Carlsen Manga!"
        assert s.authors == ["Eiichiro Oda"]
        assert s.genres == ["Action", "Adventure"]
        assert s.tags == ["Shounen"]
        assert s.age_rating == 12
        assert s.content_rating == "TEEN"
        assert s.extra["series_type"] == "Manga"

        # Book search with omnibus volume number 2 matches volume 1-3
        book_res = await prov.search("One Piece", target_type="book", volume_number=2.0, limit=5)
        assert any(c.external_id == "volume:1242" for c in book_res)
        vol = next(c for c in book_res if c.external_id == "volume:1242")
        assert vol.title == "One Piece 1-3: Das Abenteuer beginnt"
        assert vol.isbn == "9783551745811"
        # Sentinel 2999-12-31 date is stripped
        assert vol.published_date == ""

        # fetch_by_url on edition with volume_number resolves full volume
        fetched_vol = await prov.fetch_by_url(
            "https://www.manga-passion.de/editions/87", target_type="book", volume_number=1.0
        )
        assert fetched_vol is not None
        assert fetched_vol.external_id == "volume:1242"
        assert fetched_vol.confidence == 1.0
        assert fetched_vol.description == "Monkey D. Ruffy isst die Gum-Gum-Frucht."

        # fetch_by_url directly on volume URL
        fetched_direct = await prov.fetch_by_url("https://www.manga-passion.de/volumes/1242")
        assert fetched_direct is not None
        assert fetched_direct.external_id == "volume:1242"
