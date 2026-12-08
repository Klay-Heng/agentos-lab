"""Fixed offline batch: DOI/URL equivalents, content fallback, and a new paper."""

from agentos.models import DemoMemoryInput


def demo_memory_input() -> DemoMemoryInput:
    return DemoMemoryInput.model_validate(
        {
            "items": [
                {"title": "Security paper", "doi": "doi:10.1234/DEMO"},
                {"title": "Same DOI", "doi": "https://doi.org/10.1234/demo"},
                {
                    "title": "URL paper",
                    "url": "https://EXAMPLE.org/paper?id=7&utm_source=demo#top",
                },
                {"title": "Same URL", "url": "https://example.org/paper?id=7"},
                {"title": "Offline content", "abstract": "Fixed summary"},
                {"title": "Offline   content", "abstract": "Fixed\nsummary"},
                {"title": "Another paper", "abstract": "Different content"},
            ]
        }
    )
