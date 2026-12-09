"""Teste das imagens por slide: gera 1 imagem por provedor configurado, mostra custo e tempo,
roda a checagem por visão e monta um slide de exemplo com o layout real.

Pelo GitHub: Actions > Teste de imagens > Run workflow; baixe o artefato `imagens-teste` no fim da execução.
Local:       python -m scripts.teste_imagem
"""
import io
import sys
import time
from pathlib import Path

from PIL import Image

from src import config, images, render
from types import SimpleNamespace

from src.models import Point

OUT = Path("out/_teste_imagens")
SAMPLE = Point(
    heading="Um monumento que intriga há milênios",
    text=("Três pedras gigantes alinhadas formam um monumento de cerca de 4.000 anos. Sua origem sempre foi "
          "um mistério para os estudiosos."),
    image_brief=("Three enormous standing stones aligned on a green hill at sunrise, mist in the valley, "
                 "ancient landscape in England, a small group of generic distant researchers with equipment"))
CAROUSEL = SimpleNamespace(category="ciencia")


def main() -> int:
    OUT.mkdir(parents=True, exist_ok=True)
    provs = images.active_providers()
    if not provs:
        print("❌ Nenhum provedor com credenciais. Crie os segredos GEMINI_API_KEY e/ou CLOUDFLARE_ACCOUNT_ID + "
              "CLOUDFLARE_API_TOKEN.")
        return 1
    item = images.SlideItem(0, f"{SAMPLE.heading}. {SAMPLE.text}", SAMPLE.image_brief, "baixa")
    done = 0
    for prov in provs:
        t0 = time.time()
        try:
            data = images.to_jpeg(prov.generate(images.build_prompt(config.IMAGE_STYLE, item), None))
        except Exception as e:  # noqa: BLE001
            print(f"❌ {prov.name}: {e}")
            continue
        (OUT / f"{prov.name}.jpg").write_bytes(data)
        verdict = "não executada"
        if config.IMAGE_QA:
            ok, issues = images.qa_check(item, data)
            verdict = "aprovada" if ok else "reprovada: " + "; ".join(issues)
        print(f"✅ {prov.name}: {time.time() - t0:.1f}s · custo estimado US$ {prov.cost:.3f} · checagem por visão: {verdict}")
        slide = render.slide_point(CAROUSEL, SAMPLE, 1, 5, 2, 8, Image.open(io.BytesIO(data)))
        slide.convert("RGB").save(OUT / f"slide_exemplo_{prov.name}.jpg", quality=90)
        done += 1
    print(f"Arquivos em {OUT}/ (no GitHub, baixe pelo artefato `imagens-teste`).")
    return 0 if done else 1


if __name__ == "__main__":
    sys.exit(main())
