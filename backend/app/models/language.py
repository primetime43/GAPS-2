SUPPORTED_LANGUAGES = frozenset({'en', 'fr'})


def normalize_language(value) -> str:
    """Return a supported language code, falling back to English."""
    return value if value in SUPPORTED_LANGUAGES else 'en'
