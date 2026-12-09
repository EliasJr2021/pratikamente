import base64
import io

import pytest
from PIL import Image

from src import config, images, render
from src.images import ImageResult, ProviderError, SlideItem
from src.models import Carousel, Point


def jpeg(size=(1024, 576), color=(90, 110, 140)) -> bytes:
    b = io.BytesIO()
    Image.new("RGB", size, color).save(b, "JPEG")
    return b.getvalue()


class FakeProvider:
    def __init__(self, name="fake", cost=0.05, behavior=None):
        self.name, self.cost, self.calls = name, cost, 0
        self.behavior = behavior or (lambda n: jpeg())

    def available(self):
        return True

    def generate(self, prompt, ref=None):
        self.calls += 1
        out = self.behavior(self.calls)
        if isinstance(out, Exception):
            raise out
        return out


@pytest.fixture(autouse=True)
def _cfg(monkeypatch):
    monkeypatch.setattr(config, "IMAGE_QA", False)
    monkeypatch.setattr(config, "IMAGE_MAX_RETRIES", 2)
    monkeypatch.setattr(config, "IMAGE_RUN_BUDGET_USD", 1.0)
    monkeypatch.setattr(config, "IMAGE_WORKERS", 2)


def items(n=3):
    return [SlideItem(i, f"texto {i}", f"scene {i}") for i in range(n)]


def test_to_jpeg_rejects_tiny_and_converts_png():
    with pytest.raises(ProviderError):
        images.to_jpeg(jpeg((100, 100)))
    b = io.BytesIO()
    Image.new("RGBA", (800, 600), (1, 2, 3, 255)).save(b, "PNG")
    out = images.to_jpeg(b.getvalue())
    assert Image.open(io.BytesIO(out)).format == "JPEG"


def test_prompt_rules_and_symbolic_for_sensitive():
    p = images.build_prompt("STYLE", SlideItem(0, "t", "a ship", "alta"), "remove text")
    assert "STYLE" in p and "a ship" in p and "no text" in p.lower() and "symbolically" in p and "remove text" in p
    assert "symbolically" not in images.build_prompt("S", SlideItem(0, "t", "a ship", "baixa"))


def test_budget():
    b = images.Budget(0.10)
    assert b.reserve(0.05) and b.reserve(0.05) and not b.reserve(0.05)
    b.refund(0.05)
    assert b.reserve(0.05)


def test_generates_all(monkeypatch):
    monkeypatch.setattr(images, "active_providers", lambda: [FakeProvider()])
    res = images.generate_slide_images(items(3))
    assert all(r.data for r in res.values()) and abs(sum(r.cost for r in res.values()) - 0.15) < 1e-9
    assert images.summarize(res, 3).startswith("3/3 imagens geradas (fake)")


def test_qa_rejects_then_accepts(monkeypatch):
    monkeypatch.setattr(config, "IMAGE_QA", True)
    prov = FakeProvider()
    monkeypatch.setattr(images, "active_providers", lambda: [prov])
    answers = iter([(False, ["remove the text"]), (True, [])])
    monkeypatch.setattr(images, "qa_check", lambda item, data: next(answers))
    res = images.generate_slide_images(items(1))[0]
    assert res.data and res.attempts == 2 and any("QA reprovou" in n for n in res.notes)


def test_falls_back_to_second_provider_when_first_is_fatal(monkeypatch):
    bad = FakeProvider("gemini", behavior=lambda n: ProviderError("HTTP 403", fatal=True))
    good = FakeProvider("cloudflare", cost=0.001)
    monkeypatch.setattr(images, "active_providers", lambda: [bad, good])
    res = images.generate_slide_images(items(3))
    assert all(r.data and r.provider == "cloudflare" for r in res.values())
    assert bad.calls <= 2   # desligado depois da falha fatal (corridas entre threads possíveis)


def test_budget_limit_stops_generation(monkeypatch):
    monkeypatch.setattr(config, "IMAGE_RUN_BUDGET_USD", 0.06)
    monkeypatch.setattr(config, "IMAGE_WORKERS", 1)
    monkeypatch.setattr(images, "active_providers", lambda: [FakeProvider(cost=0.05)])
    res = images.generate_slide_images(items(3))
    assert sum(1 for r in res.values() if r.data) == 1
    assert any("limite de gasto" in n for r in res.values() for n in r.notes)


def test_safety_block_retries_with_symbolic_feedback(monkeypatch):
    seen = []
    prov = FakeProvider(behavior=lambda n: ProviderError("bloqueada", blocked=True) if n == 1 else jpeg())
    orig = images.build_prompt
    monkeypatch.setattr(images, "build_prompt", lambda s, i, fb="": seen.append(fb) or orig(s, i, fb))
    monkeypatch.setattr(images, "active_providers", lambda: [prov])
    res = images.generate_slide_images(items(1))[0]
    assert res.data and "symbolic" in seen[-1]


def test_no_providers_keeps_text_only(monkeypatch):
    monkeypatch.setattr(images, "active_providers", lambda: [])
    res = images.generate_slide_images(items(2))
    assert not any(r.data for r in res.values())


def test_active_providers_respects_credentials(monkeypatch):
    monkeypatch.setattr(config, "IMAGE_PROVIDERS", ["gemini", "cloudflare"])
    monkeypatch.setattr(config, "GEMINI_API_KEY", "")
    monkeypatch.setattr(config, "CLOUDFLARE_ACCOUNT_ID", "a")
    monkeypatch.setattr(config, "CLOUDFLARE_API_TOKEN", "t")
    assert [p.name for p in images.active_providers()] == ["cloudflare"]


class FakeResp:
    def __init__(self, status, payload):
        self.status_code, self._p, self.text = status, payload, str(payload)

    def json(self):
        return self._p


def test_gemini_parses_inline_data(monkeypatch):
    monkeypatch.setattr(config, "GEMINI_API_KEY", "k")
    payload = {"candidates": [{"content": {"parts": [{"text": "ok"}, {"inlineData": {"mimeType": "image/png",
              "data": base64.b64encode(b"BYTES").decode()}}]}}]}
    monkeypatch.setattr(images.requests, "post", lambda *a, **k: FakeResp(200, payload))
    assert images.Gemini().generate("p") == b"BYTES"


def test_gemini_block_and_auth_errors(monkeypatch):
    monkeypatch.setattr(config, "GEMINI_API_KEY", "k")
    monkeypatch.setattr(images.requests, "post",
                        lambda *a, **k: FakeResp(200, {"promptFeedback": {"blockReason": "SAFETY"}}))
    with pytest.raises(ProviderError) as e:
        images.Gemini().generate("p")
    assert e.value.blocked
    monkeypatch.setattr(images.requests, "post", lambda *a, **k: FakeResp(403, {"error": "x"}))
    with pytest.raises(ProviderError) as e2:
        images.Gemini().generate("p")
    assert e2.value.fatal


def test_cloudflare_parses_image(monkeypatch):
    monkeypatch.setattr(config, "CLOUDFLARE_ACCOUNT_ID", "a")
    monkeypatch.setattr(config, "CLOUDFLARE_API_TOKEN", "t")
    payload = {"result": {"image": base64.b64encode(b"IMG").decode()}, "success": True}
    monkeypatch.setattr(images.requests, "post", lambda *a, **k: FakeResp(200, payload))
    assert images.Cloudflare().generate("p") == b"IMG"


def test_qa_check_logic(monkeypatch):
    monkeypatch.setattr(config, "IMAGE_QA_MIN_SCORE", 3)
    it = SlideItem(0, "texto", "brief")
    mk = lambda **kw: {"matches_text": 4, "has_text_or_logo": False, "identifiable_real_person": False,  # noqa: E731
                       "graphic_or_disturbing": False, "hate_symbols": False, "issues": [], **kw}
    monkeypatch.setattr(images.llm, "call_tool", lambda *a, **k: mk())
    assert images.qa_check(it, jpeg()) == (True, [])
    monkeypatch.setattr(images.llm, "call_tool", lambda *a, **k: mk(matches_text=2, issues=["wrong era"]))
    ok, issues = images.qa_check(it, jpeg())
    assert not ok and issues == ["wrong era"]
    monkeypatch.setattr(images.llm, "call_tool", lambda *a, **k: mk(has_text_or_logo=True))
    assert not images.qa_check(it, jpeg())[0]

    def boom(*a, **k):
        raise RuntimeError("rede")
    monkeypatch.setattr(images.llm, "call_tool", boom)
    assert images.qa_check(it, jpeg())[0]   # falha de rede não bloqueia: há aprovação humana


def _carousel(category="ciencia"):
    from tests.fixtures import SAMPLE
    import json
    d = json.loads(json.dumps(SAMPLE))
    d["category"] = category
    return Carousel.model_validate(d)


@pytest.mark.parametrize("size", [(1024, 576), (1024, 1024), (1536, 1024)])
@pytest.mark.parametrize("text", ["Texto curto.", ("palavra " * 40)[:270]])
@pytest.mark.parametrize("category", ["ciencia", "curiosidades", "misterios", "tecnologia"])
def test_point_slide_with_image(size, text, category):
    c = _carousel(category)
    p = Point(heading="Um título de ponto razoavelmente longo para testar a quebra", text=text)
    im = render.slide_point(c, p, 2, 5, 3, 8, Image.open(io.BytesIO(jpeg(size))))
    assert im.size == (1080, 1350)
    assert im.tobytes() != render.slide_point(c, p, 2, 5, 3, 8).tobytes()


def test_point_slide_without_image_unchanged():
    c = _carousel()
    p = Point(heading="Título", text="Texto.")
    assert render.slide_point(c, p, 1, 5, 2, 8, None).tobytes() == render.slide_point(c, p, 1, 5, 2, 8).tobytes()


def test_build_slides_uses_images():
    from src import plan as plan_mod
    c = _carousel()
    p = plan_mod.make_plan(c)
    plain = render.build_slides(c, p, None)
    with_imgs = render.build_slides(c, p, None, images={0: jpeg(), 1: b"lixo"})
    assert len(plain) == len(with_imgs) == p.total_slides
    assert with_imgs[1].tobytes() != plain[1].tobytes()   # ponto 0 ganhou imagem (slide 2)
    assert with_imgs[2].tobytes() == plain[2].tobytes()   # imagem ilegível: slide só com texto


def test_ai_notice_defaults_on_with_slide_images(monkeypatch):
    import importlib
    monkeypatch.setenv("SLIDE_IMAGES", "true")
    monkeypatch.delenv("AI_IMAGE_NOTICE", raising=False)
    cfg = importlib.reload(config)
    assert cfg.AI_IMAGE_NOTICE is True
    monkeypatch.setenv("AI_IMAGE_NOTICE", "false")
    assert importlib.reload(config).AI_IMAGE_NOTICE is False
    monkeypatch.delenv("SLIDE_IMAGES")
    monkeypatch.delenv("AI_IMAGE_NOTICE")
    importlib.reload(config)
