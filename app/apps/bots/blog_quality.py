from __future__ import annotations

from collections.abc import Mapping


def article_quality_issues(article: Mapping[str, object]) -> tuple[str, ...]:
    """Return stable quality-gate identifiers for an article draft."""
    issues: list[str] = []

    content_value = article.get("content")
    content = content_value if isinstance(content_value, list) else []
    headings = 0
    paragraphs = 0
    code_examples = 0
    for item in content:
        match item:
            case {"_type": "block", "style": "h2"}:
                headings += 1
            case {"_type": "block", "style": "normal"}:
                paragraphs += 1
            case {"_type": "code", "code": str(code)} if code.strip():
                code_examples += 1
            case _:
                continue

    if headings < 3 or paragraphs < 6:
        issues.append("practical_structure")
    if code_examples < 1:
        issues.append("code_example")

    limitations_value = article.get("limitations")
    limitations = (
        limitations_value if isinstance(limitations_value, list) else []
    )
    if not any(isinstance(item, str) and item.strip() for item in limitations):
        issues.append("limitations")

    sources_value = article.get("sources")
    sources = sources_value if isinstance(sources_value, list) else []
    source_urls = {
        url
        for item in sources
        if isinstance(item, dict)
        and isinstance((url := item.get("url")), str)
        and url.startswith("https://")
    }
    if len(source_urls) < 3:
        issues.append("sources")

    return tuple(sorted(issues))
