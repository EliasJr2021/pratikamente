"""Imagens por slide: geração (Gemini / Cloudflare), checagem por visão (Claude) e orçamento por execução.

Fluxo por slide: briefing visual (escrito pelo Claude) -> gerador principal -> checagem por visão
(a imagem combina com o texto? tem texto/logotipo? rosto de pessoa real? conteúdo perturbador?) ->
até IMAGE_MAX_RETRIES novas tentativas com o feedback -> gerador reserva -> se nada servir, o slide
sai só com texto e o Issue de aprovação avisa.
"""
import base64
import io
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field

import requests
from PIL import Image

from . import config, llm
from .extract import _prompt

QA_SYSTEM = "Você é um revisor de imagens para posts educativos do Instagram. Responda só pela ferramenta."

QA_SCHEMA = {
    "type": "object",
    "properties": {
        "matches_text": {"type": "integer", "minimum": 1, "maximum": 5,
                         "description": "1 = nada a ver com o texto; 5 = ilustra fielmente o texto."},
        "has_text_or_logo": {"type": "boolean", "description": "Há letras, números, legendas, logotipos ou marca d'água?"},
        "identifiable_real_person": {"type": "boolean", "description": "Há rosto reconhecível de pessoa real?"},
        "graphic_or_disturbing": {"type": "boolean", "description": "Há violência gráfica, corpos, sangue, nudez?"},
        "hate_symbols": {"type": "boolean", "description": "Há símbolos de ódio ou extremistas?"},
        "issues": {"type": "array", "items": {"type": "string"},
                   "description": "Problemas objetivos, em inglês, prontos para virar instrução ao gerador."},
    },
    "required": ["matches_text", "has_text_or_logo", "identifiable_real_person", "graphic_or_disturbing",
                 "hate_symbols", "issues"],
}


@dataclass
class SlideItem:
    idx: int
    text: str            # texto do slide (para a checagem)
    brief: str           # descrição da cena, em inglês
    sensitivity: str = "baixa"


@dataclass
class ImageResult:
    idx: int
    data: bytes | None = None
    provider: str = ""
    cost: float = 0.0
    attempts: int = 0
    notes: list[str] = field(default_factory=list)


class ProviderError(Exception):
    def __init__(self, msg: str, fatal: bool = False, blocked: bool = False):
        super().__init__(msg)
        self.fatal = fatal      # chave/modelo inválidos: desliga o provedor nesta execução
        self.blocked = blocked  # filtro de segurança: pede cena mais simbólica


class Budget:
    """Limite de gasto estimado por execução (seguro entre threads)."""

    def __init__(self, limit: float):
        self.limit, self.spent, self._lock = limit, 0.0, threading.Lock()

    def reserve(self, cost: float) -> bool:
        with self._lock:
            if self.spent + cost > self.limit + 1e-9:
                return False
            self.spent += cost
            return True

    def refund(self, cost: float) -> None:
        with self._lock:
            self.spent = max(0.0, self.spent - cost)


# ───────────────────────── provedores ─────────────────────────

class Gemini:
    name = "gemini"

    @property
    def cost(self) -> float:
        return config.GEMINI_IMAGE_COST_USD

    def available(self) -> bool:
        return bool(config.GEMINI_API_KEY)

    def generate(self, prompt: str, ref: bytes | None = None) -> bytes:
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{config.GEMINI_IMAGE_MODEL}:generateContent"
        parts = [{"text": prompt}]
        if ref:
            parts[0]["text"] = ("Use the attached image ONLY as a reference for color palette and illustration style; "
                                "do not copy its subject.\n\n" + prompt)
            parts.append({"inline_data": {"mime_type": "image/jpeg", "data": base64.b64encode(ref).decode()}})
        body = {"contents": [{"parts": parts}],
                "generationConfig": {"responseModalities": ["TEXT", "IMAGE"], "imageConfig": {"aspectRatio": "16:9"}}}
        headers = {"x-goog-api-key": config.GEMINI_API_KEY, "Content-Type": "application/json"}
        r = None
        for attempt in range(3):
            r = requests.post(url, headers=headers, json=body, timeout=180)
            if r.status_code == 400 and "imageConfig" in r.text:
                body["generationConfig"].pop("imageConfig", None)   # versão da API sem esse campo
                continue
            if r.status_code in (429, 500, 502, 503, 504):
                time.sleep(4 * (attempt + 1))
                continue
            break
        if r.status_code in (401, 403, 404):
            raise ProviderError(f"gemini HTTP {r.status_code}: {r.text[:200]}", fatal=True)
        if r.status_code != 200:
            raise ProviderError(f"gemini HTTP {r.status_code}: {r.text[:200]}")
        data = r.json()
        for cand in data.get("candidates", []):
            for part in (cand.get("content") or {}).get("parts", []):
                inline = part.get("inlineData") or part.get("inline_data")
                if inline and inline.get("data"):
                    return base64.b64decode(inline["data"])
        reason = (data.get("promptFeedback") or {}).get("blockReason") or \
                 next((c.get("finishReason") for c in data.get("candidates", []) if c.get("finishReason")), "sem imagem")
        raise ProviderError(f"gemini não devolveu imagem ({reason})", blocked=True)


class Cloudflare:
    name = "cloudflare"

    @property
    def cost(self) -> float:
        return config.CLOUDFLARE_IMAGE_COST_USD

    def available(self) -> bool:
        return bool(config.CLOUDFLARE_ACCOUNT_ID and config.CLOUDFLARE_API_TOKEN)

    def generate(self, prompt: str, ref: bytes | None = None) -> bytes:   # FLUX schnell não usa imagem de referência
        url = (f"https://api.cloudflare.com/client/v4/accounts/{config.CLOUDFLARE_ACCOUNT_ID}"
               "/ai/run/@cf/black-forest-labs/flux-1-schnell")
        r = None
        for attempt in range(3):
            r = requests.post(url, headers={"Authorization": f"Bearer {config.CLOUDFLARE_API_TOKEN}"},
                              json={"prompt": prompt[:2000], "steps": 6}, timeout=120)
            if r.status_code in (429, 500, 502, 503, 504):
                time.sleep(4 * (attempt + 1))
                continue
            break
        if r.status_code in (401, 403, 404):
            raise ProviderError(f"cloudflare HTTP {r.status_code}: {r.text[:200]}", fatal=True)
        if r.status_code != 200:
            raise ProviderError(f"cloudflare HTTP {r.status_code}: {r.text[:200]}")
        img = ((r.json().get("result") or {}).get("image"))
        if not img:
            raise ProviderError("cloudflare não devolveu imagem", blocked=True)
        return base64.b64decode(img)


PROVIDERS = {"gemini": Gemini, "cloudflare": Cloudflare}


def active_providers() -> list:
    out = []
    for name in config.IMAGE_PROVIDERS:
        cls = PROVIDERS.get(name)
        if cls and cls().available():
            out.append(cls())
        elif cls:
            print(f"[images] provedor {name} sem credenciais; ignorado.")
    return out


# ───────────────────────── prompt, conversão e checagem ─────────────────────────

def build_prompt(style: str, item: SlideItem, feedback: str = "") -> str:
    symbolic = (" Depict the topic symbolically and without graphic content: landscape, architecture, objects, "
                "documents or silhouettes seen from far away." if item.sensitivity == "alta" else "")
    fb = f" Avoid these problems found in a previous attempt: {feedback}." if feedback else ""
    return (f"{style}\n\nScene to illustrate: {item.brief}.{symbolic}\n\n"
            "Strict rules: absolutely no text, letters, numbers, captions, logos, brand marks, watermarks or "
            "user-interface elements; no identifiable real people or celebrities (faces only generic or seen from afar); "
            "no graphic violence, gore, nudity or hateful symbols; wide 16:9 composition with a clear main subject "
            "and some room around the edges." + fb)


def to_jpeg(raw: bytes) -> bytes:
    im = Image.open(io.BytesIO(raw))
    im.load()
    if min(im.size) < 400:
        raise ProviderError(f"imagem muito pequena ({im.size})")
    buf = io.BytesIO()
    im.convert("RGB").save(buf, "JPEG", quality=92)
    return buf.getvalue()


def _image_block(data: bytes) -> dict:
    im = Image.open(io.BytesIO(data)).convert("RGB")
    im.thumbnail((1024, 1024))
    buf = io.BytesIO()
    im.save(buf, "JPEG", quality=85)
    return {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg",
                                        "data": base64.standard_b64encode(buf.getvalue()).decode()}}


def qa_check(item: SlideItem, data: bytes) -> tuple[bool, list[str]]:
    """Claude confere se a imagem ilustra o texto e respeita as regras. Falha de rede não bloqueia (há aprovação humana)."""
    try:
        text = (_prompt("imagem_qa.md") + f"\n\n<slide>\n{item.text}\n</slide>\n<briefing>\n{item.brief}\n</briefing>")
        res = llm.call_tool(QA_SYSTEM, [{"type": "text", "text": text}, _image_block(data)],
                            "registrar_imagem", "Registra a avaliação da imagem.", QA_SCHEMA, max_tokens=800)
    except Exception as e:  # noqa: BLE001
        print(f"[images] checagem por visão indisponível ({type(e).__name__}); seguindo sem ela.")
        return True, []
    issues = [str(i) for i in res.get("issues", [])]
    flags = [k for k in ("has_text_or_logo", "identifiable_real_person", "graphic_or_disturbing", "hate_symbols")
             if res.get(k)]
    ok = int(res.get("matches_text", 0)) >= config.IMAGE_QA_MIN_SCORE and not flags
    if not ok:
        issues = issues or [f"score {res.get('matches_text')} / {', '.join(flags)}"]
    return ok, issues


# ───────────────────────── orquestração ─────────────────────────

def _make_one(item: SlideItem, providers: list, ref: bytes | None, budget: Budget, disabled: set) -> ImageResult:
    res = ImageResult(idx=item.idx)
    feedback = ""
    for prov in providers:
        if prov.name in disabled:
            continue
        for _ in range(config.IMAGE_MAX_RETRIES + 1):
            if not budget.reserve(prov.cost):
                res.notes.append(f"{prov.name}: limite de gasto da execução atingido")
                break
            try:
                data = to_jpeg(prov.generate(build_prompt(config.IMAGE_STYLE, item, feedback), ref))
            except ProviderError as e:
                budget.refund(prov.cost)
                res.notes.append(f"{prov.name}: {e}")
                if e.fatal:
                    disabled.add(prov.name)
                    break
                if e.blocked:
                    feedback = "make it purely symbolic (landscape, objects, architecture), with no people"
                continue
            except Exception as e:  # noqa: BLE001  (imagem corrompida etc.)
                res.notes.append(f"{prov.name}: {type(e).__name__}: {e}")
                continue
            res.cost += prov.cost
            res.attempts += 1
            if config.IMAGE_QA:
                ok, issues = qa_check(item, data)
                if not ok:
                    feedback = "; ".join(issues)[:300]
                    res.notes.append(f"QA reprovou ({prov.name}): {feedback}")
                    continue
            res.data, res.provider = data, prov.name
            return res
    return res


def generate_slide_images(items: list[SlideItem], ref: bytes | None = None) -> dict[int, ImageResult]:
    providers = active_providers()
    if not providers:
        print("[images] nenhum provedor de imagem configurado; slides ficam só com texto.")
        return {it.idx: ImageResult(idx=it.idx, notes=["sem provedor configurado"]) for it in items}
    budget, disabled = Budget(config.IMAGE_RUN_BUDGET_USD), set()
    with ThreadPoolExecutor(max_workers=max(1, config.IMAGE_WORKERS)) as ex:
        results = list(ex.map(lambda it: _make_one(it, providers, ref, budget, disabled), items))
    return {r.idx: r for r in results}


def summarize(results: dict[int, ImageResult], total: int) -> str:
    ok = [r for r in results.values() if r.data]
    cost = sum(r.cost for r in results.values())
    provs = ", ".join(sorted({r.provider for r in ok})) or "nenhuma"
    missing = [str(r.idx + 1) for r in results.values() if not r.data]
    tail = f"; sem imagem nos tópicos {', '.join(missing)}" if missing else ""
    return f"{len(ok)}/{total} imagens geradas ({provs}), custo estimado US$ {cost:.2f}{tail}"
