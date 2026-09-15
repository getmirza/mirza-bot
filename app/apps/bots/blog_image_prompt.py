from __future__ import annotations

import base64
import binascii
import re

import httpx

from server.config import Settings
from utils.clients.media import MediaClient
from utils.clients.toolkit import toolkit_client

BLOG_IMAGE_PROMPT_TEMPLATE = (
    "Use case: editorial illustration\n"
    "Asset type: Persian technology blog featured image, landscape 3:2\n"
    "Primary request: Create a single calm, intelligent editorial visual for the article below.\n"
    "Article title: {title}\n"
    "Article topic: {topic}\n"
    "Article summary: {excerpt}\n"
    "Visual metaphor: {visual_metaphor}\n"
    "Scene/backdrop: A quiet, precise workspace with generous negative space; abstract document sheets, audio waveforms, structured text, and subtle circuit traces arranged as one coherent scene.\n"
    "Subject: Mirza, represented as a small helpful paper-and-circuit companion mark or abstract assistant presence; never a human portrait, mascot, robot, or cartoon character.\n"
    "Style/medium: Premium editorial illustration, restrained semi-flat 3D paper and glass forms, crisp edges, subtle grain, technically credible, no photorealistic stock-photo look.\n"
    "Composition/framing: Landscape 3:2, one clear focal idea, balanced asymmetry, visual hierarchy that survives as a small blog card, no important detail near the crop edges.\n"
    "Lighting/mood: Soft daylight, quiet confidence, thoughtful and useful, never dramatic or futuristic.\n"
    "Color palette: Cool white, mist gray, slate navy, and restrained Mirza accents only: electric blue #075DF0, sky blue #16AEED, mint #13D8B8. Use accents sparingly.\n"
    "Materials/textures: Matte paper, clean glass, fine ink lines, subtle technical texture; no glossy plastic, neon glow, or noisy gradients.\n"
    "Text (verbatim): none. Do not render any letters, words, numbers, UI labels, logos, watermark, or fake typography in the image.\n"
    "Constraints: The image must communicate the article idea without literal text, remain brand-consistent with Mirza's document-and-circuit identity, and leave calm negative space.\n"
    "Avoid: purple, magenta, red, orange, yellow, extra accent colors, stock photography, generic AI robot imagery, smiling people, clutter, split panels, collage, screenshot, app UI, watermark, illegible text, aggressive cyberpunk, excessive glow.\n"
)


def build_blog_image_prompt(
    *, title: str, topic: str, excerpt: str, visual_metaphor: str
) -> str:
    values = {
        "title": title.strip(),
        "topic": topic.strip(),
        "excerpt": excerpt.strip(),
        "visual_metaphor": visual_metaphor.strip(),
    }
    return BLOG_IMAGE_PROMPT_TEMPLATE.format(**values)


def _safe_filename(title: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")[:60]
    return f"mirza-blog-{slug or 'article'}.png"


async def generate_and_store_blog_image(
    *, title: str, topic: str, excerpt: str, visual_metaphor: str
) -> str:
    prompt = build_blog_image_prompt(
        title=title,
        topic=topic,
        excerpt=excerpt,
        visual_metaphor=visual_metaphor,
    )
    async with toolkit_client(request_timeout=180.0) as client:
        response = await client.post(
            "/openai/v1/images/generations",
            json={
                "model": Settings.blog_image_model,
                "prompt": prompt,
                "n": 1,
                "size": "1024x1024",
                "quality": "auto",
                "response_format": "url",
                "user_id": Settings.blog_image_user_id,
            },
        )
        response.raise_for_status()
        payload = response.json()
    if not isinstance(payload, dict):
        raise ValueError("Image generation returned an invalid response")
    items = payload.get("data")
    if not isinstance(items, list) or not items or not isinstance(items[0], dict):
        raise ValueError("Image generation returned no image")
    item = items[0]
    image_url = item.get("url")
    image_bytes: bytes
    if isinstance(image_url, str) and image_url:
        async with httpx.AsyncClient(timeout=120.0, follow_redirects=True) as client:
            image_response = await client.get(image_url)
            image_response.raise_for_status()
            image_bytes = image_response.content
    else:
        encoded = item.get("b64_json")
        if not isinstance(encoded, str) or not encoded:
            raise ValueError("Image generation returned no downloadable image")
        try:
            image_bytes = base64.b64decode(encoded, validate=True)
        except (ValueError, binascii.Error) as exc:
            raise ValueError("Image generation returned invalid base64") from exc

    url, file_id = await MediaClient.upload_with_id(
        image_bytes,
        _safe_filename(title),
        user_id=Settings.blog_image_user_id,
    )
    await MediaClient.set_public_read(file_id)
    return url
