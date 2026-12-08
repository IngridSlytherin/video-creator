"""
Vídeo de programação: editor de código na tela, código sendo digitado, zoom e destaque no trecho que a
narração explica, pergunta para quem assiste, rótulo e saída do terminal.

Uso:
    python -I pipeline/gerar_codigo.py exemplos/codigo-exemplo.json          (Short, em pé)
    python -I pipeline/gerar_codigo.py exemplos/codigo-longo-exemplo.json    (vídeo longo, deitado)

Short: o roteiro tem "codigo" (texto do programa) e "segmentos" (o que a voz fala).
Vídeo longo ("formato": "longo"): "capitulos", cada um com "titulo", "codigo", "arquivo" e "segmentos";
cada capítulo mostra o seu código e começa com um cartão "2. Laço while". "capa" (2 a 4 palavras) e
"capaLinha" (linha em destaque) vão para a thumbnail.

Cada segmento tem "acoes", que começam junto com aquele trecho da fala:
    {"tipo": "digitar"}                                  digita o código todo
    {"tipo": "foco", "linha": 3, "trecho": "i++"}        zoom e destaque (linha 1 = primeira)
    {"tipo": "pergunta", "texto": "O que o i++ faz?"}    cartão com a pergunta
    {"tipo": "rotulo", "linha": 3, "trecho": "i++", "texto": "i = i + 1"}
    {"tipo": "saida", "linhas": ["0", "1"]}              terminal mostrando a saída
    {"tipo": "geral"}                                    volta a mostrar o código inteiro
    {"tipo": "fim", "texto": "..."}                      cartão final
"atraso" (segundos) atrasa uma ação dentro do trecho. "pausaDepois": true dá um tempo para pensar
depois daquele trecho (use depois da pergunta). Resultado em saida/<slug>/.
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

PAUSA_PARA_PENSAR = 1.8  # segundos de silêncio depois de um trecho com "pausaDepois" (e entre capítulos)

# Palavras que a voz lê errado e como escrever para ela acertar (só no texto que vai para a voz; a legenda
# continua como no código). "if" em minúsculas a voz soletra ("i efe", como a sigla IF); "If" sai como em inglês.
# Conferido com o Whisper: ele ouviu "EF" para "if" e "if" para "If".
PRONUNCIA = [(re.compile(r"\bif\b"), "If", re.compile(r"^If\b"), "if")]


def para_voz(texto):
    for padrao, troca, _, _ in PRONUNCIA:
        texto = padrao.sub(troca, texto)
    return texto


def de_volta(palavra):
    for _, _, padrao, original in PRONUNCIA:
        palavra = padrao.sub(original, palavra)
    return palavra


def main(caminho):
    roteiro = json.loads(Path(caminho).read_text(encoding="utf-8"))
    slug = roteiro["slug"]
    pasta_pub = RAIZ / "public" / "projetos" / slug
    pasta_saida = RAIZ / "saida" / slug
    shutil.rmtree(pasta_pub, ignore_errors=True)
    pasta_pub.mkdir(parents=True)
    pasta_saida.mkdir(parents=True, exist_ok=True)
    log(f"=== {slug} (código) ===")

    # vídeo longo: um código por capítulo; Short: um código só (o roteiro inteiro é um "capítulo")
    longo = roteiro.get("formato") == "longo"
    capitulos = roteiro["capitulos"] if longo else [
        {"codigo": roteiro["codigo"], "arquivo": roteiro.get("arquivo"), "segmentos": roteiro["segmentos"]}]

    # a pausa "de capítulo" do gerador vira o tempo para pensar (depois da pergunta) e a troca de capítulo
    gv.PAUSA_ENTRE_CAPITULOS = PAUSA_PARA_PENSAR
    planos, segs = [], []  # planos: (número do capítulo, segmento do roteiro)
    for ci, cap in enumerate(capitulos):
        for si, s in enumerate(cap["segmentos"]):
            anterior = planos[-1][1] if planos else {}
            segs.append({"texto": para_voz(s["texto"]),
                         "primeiroDoCapitulo": bool(anterior.get("pausaDepois")) or (si == 0 and ci > 0)})
            planos.append((ci, s))
    velocidade = roteiro.get("velocidadeVoz") or gv.ENV.get("VELOCIDADE_VOZ", "+0%")
    duracao = gv.gerar_narracao(segs, pasta_pub, velocidade, voz=roteiro.get("voz"))
    for seg in segs:  # a legenda mostra a palavra como no código ("if", não "If")
        for p in seg["palavras"]:
            p["texto"] = de_volta(p["texto"])

    passos = []
    for (ci, s), seg in zip(planos, segs):
        for a in s.get("acoes", []):
            atraso = float(a.get("atraso", 0))
            passos.append({**{k: v for k, v in a.items() if k != "atraso"},
                           "inicio": round(seg["inicio"] + atraso, 3),
                           "duracao": round(float(a.get("duracao", seg["duracao"] - atraso)), 3)})
    blocos = []
    for ci, cap in enumerate(capitulos):
        inicio = next(seg["inicio"] for (c, _), seg in zip(planos, segs) if c == ci)
        blocos.append({"inicio": round(inicio, 3), "codigo": cap["codigo"],
                       "arquivo": cap.get("arquivo") or roteiro.get("arquivo", "Main.java"),
                       **({"titulo": cap.get("titulo", ""), "numero": ci + 1} if longo else {})})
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
        "blocos": blocos,
        "linguagem": roteiro.get("linguagem", ""),
        "tituloTela": roteiro.get("tituloTela", ""),
        "marca": roteiro.get("marca", ""),
        "passos": passos,
        "efeitos": efeitos,
        "capa": roteiro.get("capa") or roteiro.get("tituloTela", ""),
        "capaLinha": roteiro.get("capaLinha"),
    }
    arq_props = pasta_pub / "props.json"
    arq_props.write_text(json.dumps(props, ensure_ascii=False, indent=2), encoding="utf-8")
    composicao = "CodigoLongo" if longo else "Codigo"
    log(f"Renderizando vídeo de código ({duracao / 60:.1f} min)...")
    gv.npx("remotion", "render", "src/index.ts", composicao, str(pasta_saida / "video.mp4"), f"--props={arq_props}")
    if longo:
        log("Gerando thumbnail...")
        gv.npx("remotion", "still", "src/index.ts", "CodigoThumb", str(pasta_saida / "thumbnail.png"),
               f"--props={arq_props}", "--frame=0")
    escrever_publicacao(roteiro, duracao, pasta_saida, blocos if longo else None)
    (pasta_saida / "info.json").write_text(
        json.dumps({"formato": "longo" if longo else "short", "origem": "codigo"}), encoding="utf-8")
    log(f"Pronto! Pasta: saida/{slug}")


# Hashtags dos vídeos de programação. O YouTube mostra as 3 primeiras em cima do título: linguagem, assunto e
# #programacao. Depois vêm as de nicho da linguagem, as fixas do canal, o resto do assunto e as gerais.
TAGS_LINGUAGEM = {
    "java": ["java", "javaparainiciantes", "aprenderjava"],
    "python": ["python", "pythonparainiciantes", "aprenderpython"],
    "javascript": ["javascript", "javascriptparainiciantes", "aprenderjavascript"],
    "csharp": ["csharp", "dotnet", "aprendercsharp"],
    "c": ["linguagemc", "programacaoemc"],
}
TAGS_GERAIS = ["programacao", "logicadeprogramacao", "aprenderaprogramar", "programacaoparainiciantes"]
# genéricas demais (muito usadas por outros assuntos) ou que não dizem nada do vídeo
TAGS_FRACAS = {"dev", "codigo", "code", "coding", "programming", "tecnologia", "tech", "ti", "computacao",
               "shorts", "short", "viral", "fyp", "foryou", "explore"}
MAX_TAGS = 12


def montar_tags(roteiro, longo):
    pub = roteiro.get("publicacao") or {}
    linguagem = TAGS_LINGUAGEM.get(roteiro.get("linguagem", ""), [])
    ling_nomes = {t for ts in TAGS_LINGUAGEM.values() for t in ts}
    gerais = set(TAGS_GERAIS)
    assunto = [t for t in map(gv.hashtag, pub.get("hashtags", []))
               if t and t not in TAGS_FRACAS and t not in ling_nomes and t not in gerais]
    canal = [t for t in map(gv.hashtag, roteiro.get("hashtagsCanal") or []) if t]
    ordem = (linguagem[:1] + assunto[:1] + ["programacao"] + linguagem[1:2] + canal + assunto[1:4]
             + ["logicadeprogramacao"] + linguagem[2:] + TAGS_GERAIS[2:])
    tags = list(dict.fromkeys(t for t in ordem if t))[:MAX_TAGS - (0 if longo else 1)]
    return tags if longo else tags + ["shorts"]


def escrever_publicacao(roteiro, duracao, pasta, blocos=None):
    """publicacao.txt no mesmo formato dos outros vídeos (o painel separa os blocos para copiar).
    blocos: os capítulos do vídeo longo (viram as marcações de capítulo do YouTube na descrição)."""
    pub = roteiro.get("publicacao") or {}
    tags = montar_tags(roteiro, longo=bool(blocos))
    com, sem = " ".join(f"#{t}" for t in tags), ", ".join(tags)
    destaque = " ".join(f"#{t}" for t in tags[:3])  # as 3 que aparecem em cima do título
    capitulos = ""
    if blocos:
        capitulos = "CAPÍTULOS\n" + "\n".join(f"{gv.tempo(b['inicio'])} {b['titulo']}" for b in blocos) + "\n\n"
    convite = ("👉 Inscreva-se para aprender programação passo a passo.\n\n" if blocos
               else "👉 Siga o canal para aprender um conceito de programação por dia.\n\n")
    descricao = (f"{pub.get('descricao', '').strip()}\n\n{capitulos}"
                 "💬 Comente qual conceito você quer ver no próximo vídeo!\n"
                 f"{convite}Narração com voz sintética.\n\n{com}")
    titulo_tiktok = re.sub(r"\s*#\S+", "", pub.get("titulo", "")).strip()
    tiktok_tags = " ".join(f"#{t}" for t in [t for t in tags if t != "shorts"][:4] + ["fyp"])
    avisos = "".join(f"- {a}\n" for a in roteiro.get("avisos") or [])
    thumb = "- Thumbnail: envie o arquivo thumbnail.png desta pasta.\n" if blocos else ""
    tiktok = "" if blocos else f"""
================ PARA O TIKTOK (legenda: copie até a próxima linha) ================
{titulo_tiktok}

💬 Comente qual conceito você quer ver no próximo vídeo!

{tiktok_tags}
=============================================================================
- Em "Mais opções", ative "Conteúdo gerado por IA" (a narração é voz sintética).
"""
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
- As 3 primeiras hashtags ({destaque}) aparecem em cima do título: não mude a ordem.
- Em "Conteúdo alterado ou sintético": marque SIM (a narração é voz sintética).
- Público: "Não, não é conteúdo para crianças".
{thumb}{('PONTOS PARA CONFERIR NO CÓDIGO' + chr(10) + avisos) if avisos else ''}
DURAÇÃO: {gv.tempo(duracao)}
{tiktok}"""
    (pasta / "publicacao.txt").write_text(texto, encoding="utf-8")


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit(__doc__)
    main(sys.argv[1])
