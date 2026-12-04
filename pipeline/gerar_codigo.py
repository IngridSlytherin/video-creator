"""
Vídeo de programação (protótipo): editor de código na tela, código sendo digitado, zoom e destaque
no trecho que a narração explica, pergunta para quem assiste, rótulo e saída do terminal.

Uso:
    python -I pipeline/gerar_codigo.py exemplos/codigo-exemplo.json

O roteiro tem "codigo" (texto do programa) e "segmentos" (o que a voz fala), cada um com "acoes"
que começam junto com aquele trecho da fala:
    {"tipo": "digitar"}                                  digita o código todo
    {"tipo": "foco", "linha": 3, "trecho": "i++"}        zoom e destaque (linha 1 = primeira)
    {"tipo": "pergunta", "texto": "O que o i++ faz?"}    cartão com a pergunta
    {"tipo": "rotulo", "linha": 3, "trecho": "i++", "texto": "i = i + 1"}
    {"tipo": "saida", "linhas": ["0", "1"]}              terminal mostrando a saída
    {"tipo": "geral"}                                    volta a mostrar o código inteiro
    {"tipo": "fim", "texto": "..."}                      cartão final
"atraso" (segundos) atrasa uma ação dentro do trecho. "pausaDepois": true dá um tempo para pensar
depois daquele trecho (use depois da pergunta). Resultado em saida/<slug>/video.mp4.
"""
import importlib.util
import json
import random
import re
import shutil
import sys
from pathlib import Path

RAIZ = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location("gerar_video", RAIZ / "pipeline" / "gerar_video.py")
gv = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(gv)
log = gv.log

PAUSA_PARA_PENSAR = 1.8  # segundos de silêncio depois de um trecho com "pausaDepois"


def main(caminho):
    roteiro = json.loads(Path(caminho).read_text(encoding="utf-8"))
    slug = roteiro["slug"]
    pasta_pub = RAIZ / "public" / "projetos" / slug
    pasta_saida = RAIZ / "saida" / slug
    shutil.rmtree(pasta_pub, ignore_errors=True)
    pasta_pub.mkdir(parents=True)
    pasta_saida.mkdir(parents=True, exist_ok=True)
    log(f"=== {slug} (código) ===")

    # a pausa "de capítulo" do gerador vira o tempo para pensar depois da pergunta
    gv.PAUSA_ENTRE_CAPITULOS = PAUSA_PARA_PENSAR
    segs = []
    for i, s in enumerate(roteiro["segmentos"]):
        anterior = roteiro["segmentos"][i - 1] if i else {}
        segs.append({"texto": s["texto"], "primeiroDoCapitulo": bool(anterior.get("pausaDepois"))})
    velocidade = roteiro.get("velocidadeVoz") or gv.ENV.get("VELOCIDADE_VOZ", "+0%")
    duracao = gv.gerar_narracao(segs, pasta_pub, velocidade, voz=roteiro.get("voz"))

    passos = []
    for s, seg in zip(roteiro["segmentos"], segs):
        for a in s.get("acoes", []):
            atraso = float(a.get("atraso", 0))
            passos.append({**{k: v for k, v in a.items() if k != "atraso"},
                           "inicio": round(seg["inicio"] + atraso, 3),
                           "duracao": round(float(a.get("duracao", seg["duracao"] - atraso)), 3)})
    try:
        sons = gv._carregar_modulo("efeitos").arquivos()
        efeitos = [{"arquivo": sons["pop"], "volume": 0.3, "inicio": round(p["inicio"] + 0.05, 3)}
                   for p in passos if p["tipo"] in ("pergunta", "rotulo", "fim")]
    except Exception:  # noqa: BLE001
        efeitos = []

    musicas = sorted((RAIZ / "public" / "musica").glob("*.mp3"))
    props = {
        "duracaoSegundos": round(duracao + 0.6, 2),
        "narracao": f"projetos/{slug}/narracao.mp3",
        "musica": f"musica/{random.choice(musicas).name}" if musicas else None,
        "palavras": [p for s in segs for p in s["palavras"]],
        "codigo": roteiro["codigo"],
        "linguagem": roteiro.get("linguagem", ""),
        "arquivo": roteiro.get("arquivo", "Main.java"),
        "tituloTela": roteiro.get("tituloTela", ""),
        "marca": roteiro.get("marca", ""),
        "passos": passos,
        "efeitos": efeitos,
    }
    arq_props = pasta_pub / "props.json"
    arq_props.write_text(json.dumps(props, ensure_ascii=False, indent=2), encoding="utf-8")
    log(f"Renderizando vídeo de código ({duracao:.0f} s)...")
    gv.npx("remotion", "render", "src/index.ts", "Codigo", str(pasta_saida / "video.mp4"), f"--props={arq_props}")
    escrever_publicacao(roteiro, duracao, pasta_saida)
    (pasta_saida / "info.json").write_text(json.dumps({"formato": "short", "origem": "codigo"}), encoding="utf-8")
    log(f"Pronto! Pasta: saida/{slug}")


def escrever_publicacao(roteiro, duracao, pasta):
    """publicacao.txt no mesmo formato dos outros vídeos (o painel separa os blocos para copiar)."""
    pub = roteiro.get("publicacao") or {}
    tags = list(dict.fromkeys(t for t in map(gv.hashtag, pub.get("hashtags", [])) if t))
    if "shorts" not in tags:
        tags.append("shorts")
    com, sem = " ".join(f"#{t}" for t in tags), ", ".join(tags)
    descricao = (f"{pub.get('descricao', '').strip()}\n\n"
                 "💬 Comente qual conceito você quer ver no próximo vídeo!\n"
                 "👉 Siga o canal para aprender um conceito de programação por dia.\n\n"
                 "Narração com voz sintética.\n\n" + com)
    titulo_tiktok = re.sub(r"\s*#\S+", "", pub.get("titulo", "")).strip()
    tiktok_tags = " ".join(f"#{t}" for t in [t for t in tags if t != "shorts"][:4] + ["fyp"])
    avisos = "".join(f"- {a}\n" for a in roteiro.get("avisos") or [])
    texto = f"""TÍTULO
{pub.get('titulo', '')}

================ DESCRIÇÃO (copie tudo até a próxima linha) ================
{descricao}
=============================================================================

HASHTAGS COM #
{com}

HASHTAGS SEM # (cole no campo "Tags" do YouTube Studio)
{sem}

AO PUBLICAR NO YOUTUBE STUDIO
- Em "Conteúdo alterado ou sintético": marque SIM (a narração é voz sintética).
- Público: "Não, não é conteúdo para crianças".
{('PONTOS PARA CONFERIR NO CÓDIGO' + chr(10) + avisos) if avisos else ''}
DURAÇÃO: {gv.tempo(duracao)}

================ PARA O TIKTOK (legenda: copie até a próxima linha) ================
{titulo_tiktok}

💬 Comente qual conceito você quer ver no próximo vídeo!

{tiktok_tags}
=============================================================================
- Em "Mais opções", ative "Conteúdo gerado por IA" (a narração é voz sintética).
"""
    (pasta / "publicacao.txt").write_text(texto, encoding="utf-8")


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit(__doc__)
    main(sys.argv[1])
