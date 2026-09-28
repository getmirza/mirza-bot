from __future__ import annotations

from apps.bots.blog_quality import article_quality_issues


def test_generic_article_fails_quality_gate() -> None:
    article = {
        "title": "هوش مصنوعی و آینده",
        "excerpt": "هوش مصنوعی بهره‌وری را بیشتر می‌کند.",
        "content": [
            {
                "_type": "block",
                "style": "normal",
                "children": [{"_type": "span", "text": "یک متن کلی."}],
            }
        ],
    }

    issues = article_quality_issues(article)

    assert set(issues) == {
        "code_example",
        "limitations",
        "practical_structure",
        "sources",
    }


def test_evidence_based_article_passes_quality_gate() -> None:
    article = {
        "title": "ساخت ابزار خط فرمان با JEV",
        "excerpt": "یک مسئله مشخص را با کد قابل اجرا حل می‌کنیم.",
        "limitations": ["این روش برای ورودی دودویی مناسب نیست."],
        "sources": [
            {"title": "Official documentation", "url": "https://example.com/docs"},
            {"title": "Source repository", "url": "https://github.com/example/jev"},
            {"title": "Release notes", "url": "https://example.com/releases"},
        ],
        "content": [
            *[
                {
                    "_type": "block",
                    "style": "h2",
                    "children": [{"_type": "span", "text": heading}],
                }
                for heading in ["مسئله", "راه‌حل", "نتیجه"]
            ],
            *[
                {
                    "_type": "block",
                    "style": "normal",
                    "children": [{"_type": "span", "text": paragraph}],
                }
                for paragraph in [
                    "نیاز واقعی و مخاطب مشخص است.",
                    "مراحل اجرا با ورودی واقعی توضیح داده می‌شود.",
                    "خروجی اندازه‌گیری و با گزینه دیگر مقایسه می‌شود.",
                    "خطاهای رایج و روش رفع آن‌ها بررسی می‌شود.",
                    "در پایان خواننده یک ابزار قابل استفاده دارد.",
                    "محدودیت و زمان استفاده‌نکردن نیز روشن است.",
                ]
            ],
            {"_type": "code", "language": "python", "code": "print('hello')"},
        ],
    }

    assert article_quality_issues(article) == ()
