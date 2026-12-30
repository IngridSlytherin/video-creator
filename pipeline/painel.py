"""Painel do gerador de vídeos: interface local no navegador.

Uso:
    python -I pipeline/painel.py        (ou dê dois cliques em "Abrir painel.bat")

Abre http://localhost:8765. Só funciona neste computador (não fica na internet).
"""
import importlib.util
import json
import mimetypes
import os
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
import unicodedata
import webbrowser
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

sys.stdout.reconfigure(encoding="utf-8")

RAIZ = Path(__file__).resolve().parent.parent
PORTA = 8765
SAIDA = RAIZ / "saida"
ROTEIROS = RAIZ / "roteiros"
RADAR = RAIZ / "dados" / "radar"
PUBLICADOS = RAIZ / "dados" / "publicados.json"
PAGINA = RAIZ / "painel" / "index.html"
NOME_SEGURO = re.compile(r"^[A-Za-z0-9._-]+$")
EXTENSOES_VIDEO = {".mp4", ".mov", ".m4v", ".webm", ".mkv", ".avi"}
LIMITE_ENVIO = 4 * 1024**3  # 4 GB


def slugificar(texto):
    t = unicodedata.normalize("NFKD", texto).encode("ascii", "ignore").decode().lower()
    return re.sub(r"[^a-z0-9]+", "-", t).strip("-")


# ---------------------------------------------------------------- tarefa em andamento
RE_RENDER = re.compile(r"Rendered (\d+)/(\d+)")
RE_ENCODE = re.compile(r"Encoded (\d+)/(\d+)")
RE_BUNDLE = re.compile(r"Bundling (\d+)%")
RE_TRECHO = re.compile(r"trecho (\d+)/(\d+)")
RE_ETAPA = re.compile(r"\[etapa (\d+)/(\d+)\] (.+)")
CODIGO_REINICIAR = 3  # "Abrir painel.bat" reabre o painel quando ele sai com este código
ETAPAS_RADAR = [("Wikipedia", "Wikipedia"), ("Google Notícias", "Google Notícias"),
                ("Google Trends", "Google Trends"), ("YouTube", "YouTube")]


class Tarefa:
    """Só uma tarefa por vez (radar ou geração de vídeo), com progresso lido do registro."""

    def __init__(self):
        self.lock = threading.Lock()
        self.tipo = self.alvo = self.inicio = self.codigo = None
        self.linhas = []
        self.rodando = False
        self.total_videos = 1
        self.avisos = []

    def iniciar(self, tipo, alvo, comando, total_videos=1, entrada=None, ao_terminar=None, continuar=False):
        """entrada: texto enviado ao programa (pedido ao Claude).
        ao_terminar: função que recebe a resposta final do Claude e devolve o resultado; se o resultado
        trouxer "seguir" (argumentos de iniciar), essa segunda tarefa começa logo em seguida.
        continuar: usado só nesse encadeamento (a tarefa anterior ainda conta como rodando)."""
        with self.lock:
            if self.rodando and not continuar:
                return False
            if not continuar:
                self.avisos = []
            self.tipo, self.alvo, self.linhas = tipo, alvo, []
            self.rodando, self.codigo, self.inicio = True, None, datetime.now()
            self.total_videos = total_videos
            self.video, self.nome_video, self.etapa, self.pct = 0, alvo, "Começando", 0.0
            self.resposta, self.resultado, self.ao_terminar = "", None, ao_terminar
            self.ultima_saida = time.time()  # para avisar quando a tarefa parece parada
            self.ferramentas = 0
        threading.Thread(target=self._rodar, args=(comando, entrada), daemon=True).start()
        return True

    def _evento_claude(self, linha):
        """Lê um evento do Claude (stream-json) e traduz para etapa/registro."""
        try:
            ev = json.loads(linha)
        except ValueError:
            return linha
        if ev.get("type") == "result":
            self.resposta = ev.get("result") or ""
            if ev.get("is_error"):
                return "Erro do Claude: " + self.resposta[:300]
            self.pct = 0.98
            return None
        if ev.get("type") != "assistant":
            return None
        textos = []
        for parte in ev.get("message", {}).get("content", []):
            if parte.get("type") != "tool_use":
                continue
            nome, entrada = parte.get("name", ""), parte.get("input", {})
            self.ferramentas += 1
            self.pct = min(0.9, 0.08 + 0.07 * self.ferramentas)
            alvo = Path(str(entrada.get("file_path") or entrada.get("path") or entrada.get("pattern") or "")).name
            if nome in ("Write", "Edit"):
                self.etapa = "Criando a lista de temas" if self.tipo == "temas" else "Escrevendo o roteiro"
                textos.append(f"Escrevendo {alvo}")
            elif nome in ("WebSearch", "WebFetch"):
                self.etapa = "Conferindo os fatos"
                textos.append("Pesquisando: " + str(entrada.get("query") or entrada.get("url") or "")[:90])
            else:
                if self.etapa == "Começando":
                    self.etapa = "Lendo o que funciona no canal"
                textos.append(f"Lendo {alvo}" if nome == "Read" else f"Procurando arquivos ({alvo or 'projeto'})")
        return "\n".join(textos) or None

    def _analisar(self, linha):
        """Atualiza etapa e porcentagem. Devolve True se a linha deve ir para o registro."""
        m = RE_ETAPA.match(linha)  # formato genérico: "[etapa 2/3] Instalando..."
        if m:
            self.etapa = m.group(3)
            self.pct = (int(m.group(1)) - 1) / int(m.group(2)) if m.group(3) != "Pronto" else 1.0
            return True
        if self.tipo == "radar":
            for i, (chave, nome) in enumerate(ETAPAS_RADAR):
                if linha.startswith(chave):
                    self.etapa, self.pct = f"Consultando {nome}", i / len(ETAPAS_RADAR)
            if linha.startswith("Relatório:"):
                self.etapa, self.pct = "Relatório pronto", 1.0
            return True
        if self.tipo == "cortes" and (m := re.search(r"transcrevendo\.\.\. (\d+)%", linha)):
            self.pct = 1 / 3 + int(m.group(1)) / 300  # etapa 2 de 3
            return True
        m = re.search(r"=== (\S+) \((\w+)\) ===", linha)
        if m:
            self.video += 1
            self.nome_video = m.group(1)
            self.etapa, self.pct = "Começando", 0.0
        elif "Sintetizando som" in linha:
            self.etapa, self.pct = "Criando o som", max(self.pct, 0.02)
        elif "Juntando os sons" in linha:
            self.etapa, self.pct = "Criando o som", 0.10
        elif "Buscando imagens para" in linha:
            self.etapa, self.pct = "Baixando as imagens", max(self.pct, 0.15)
        elif "trechos de imagem" in linha:
            self.etapa, self.pct = "Preparando as imagens", 0.30
        elif "Montando as transições" in linha:
            self.etapa, self.pct = "Montando o vídeo", 0.60
        elif "Juntando imagem e som" in linha:
            self.etapa, self.pct = "Juntando imagem e som", 0.85
        elif "Cortando o trecho" in linha:
            self.etapa, self.pct = "Cortando o trecho", 0.03
        elif "Preparando o seu vídeo" in linha:
            self.etapa, self.pct = "Preparando o seu vídeo", 0.01
        elif "Gerando narração" in linha:
            self.etapa, self.pct = "Gravando a narração", 0.15 if self.tipo == "dublar" else 0.02
        elif "Narração pronta" in linha:
            self.pct = 0.10
        elif "Buscando clipes" in linha:
            self.etapa = "Baixando clipes do Pexels"
        elif (m := RE_TRECHO.search(linha)):
            self.pct = 0.10 + 0.25 * int(m.group(1)) / int(m.group(2))
        elif "Renderizando" in linha:
            self.etapa, self.pct = "Preparando a montagem", 0.35
        elif (m := RE_BUNDLE.search(linha)):
            self.pct = 0.35 + 0.03 * int(m.group(1)) / 100
            return False
        elif (m := RE_RENDER.search(linha)):
            self.etapa = "Montando o vídeo"
            self.pct = 0.38 + 0.57 * int(m.group(1)) / max(1, int(m.group(2)))
            return False
        elif (m := RE_ENCODE.search(linha)):
            self.etapa = "Finalizando o arquivo"
            self.pct = 0.95 + 0.04 * int(m.group(1)) / max(1, int(m.group(2)))
            return False
        elif "Gerando thumbnail" in linha:
            self.etapa, self.pct = "Criando a thumbnail", 0.99
        elif "Pronto!" in linha or "publicacao.txt atualizado" in linha:
            self.etapa, self.pct = "Pronto", 1.0
        return True

    def _rodar(self, comando, entrada):
        env = {**os.environ, "PYTHONIOENCODING": "utf-8"}
        env.pop("CLAUDECODE", None)
        claude = self.tipo in ("ideias", "roteiro", "temas", "pronto", "relaxtextos", "codigotextos", "codigoideias")
        try:
            proc = subprocess.Popen(
                comando, cwd=RAIZ, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                stdin=subprocess.PIPE if entrada else subprocess.DEVNULL,
                text=True, encoding="utf-8", errors="replace", env=env,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            if entrada:
                proc.stdin.write(entrada)
                proc.stdin.close()
            for linha in proc.stdout:
                self.ultima_saida = time.time()
                linha = linha.strip()
                if not linha:
                    continue
                with self.lock:
                    if claude:
                        texto = self._evento_claude(linha)
                        if texto:
                            self.linhas.append(texto)
                    elif self._analisar(linha):
                        self.linhas.append(linha)
                    del self.linhas[:-400]
            self.codigo = proc.wait()
        except OSError as e:
            self.linhas.append(f"Erro ao iniciar: {e}")
            self.codigo = -1
        if self.codigo == 0 and self.ao_terminar:
            try:
                self.resultado = self.ao_terminar(self.resposta)
                self.etapa, self.pct = "Pronto", 1.0
            except Exception as e:  # resposta fora do formato esperado
                self.linhas.append(f"Não consegui usar a resposta do Claude: {e}")
                self.linhas.append(self.resposta[:600])
                self.codigo = 1
        seguir = self.resultado.pop("seguir", None) if self.codigo == 0 and isinstance(self.resultado, dict) else None
        if seguir:
            self.avisos = self.resultado.get("avisos") or []
            self.iniciar(**seguir, continuar=True)
            return
        self.rodando = False
        if self.tipo == "atualizar" and self.codigo == 0:
            # Sai com o código 3: o "Abrir painel.bat" entende como "reabrir" e sobe a versão nova.
            threading.Timer(2.5, os._exit, args=(CODIGO_REINICIAR,)).start()

    def estado(self):
        with self.lock:
            if not self.tipo:
                return {"tipo": None, "rodando": False}
            video = max(1, min(self.video, self.total_videos))
            geral = (video - 1 + self.pct) / self.total_videos if self.tipo in ("gerar", "cortar") else self.pct
            if not self.rodando and self.codigo == 0:
                geral = 1.0
            return {
                "tipo": self.tipo, "alvo": self.alvo, "rodando": self.rodando, "codigo": self.codigo,
                "inicio": self.inicio.strftime("%H:%M"),
                "minutos": round((datetime.now() - self.inicio).total_seconds() / 60, 1),
                "semNovidade": round(time.time() - getattr(self, "ultima_saida", time.time())) if self.rodando else 0,
                "etapa": self.etapa, "video": video, "totalVideos": self.total_videos,
                "nomeVideo": self.nome_video, "pctVideo": round(self.pct * 100),
                "pctGeral": round(geral * 100), "linhas": self.linhas[-80:],
                "resultado": self.resultado, "avisos": self.avisos,
            }


TAREFA = Tarefa()


# ---------------------------------------------------------------- versão nova no GitHub
INICIO_SERVIDOR = datetime.now().isoformat(timespec="seconds")
ATUALIZACAO = {"git": False, "novidades": [], "remoto": None, "alterados": False, "verificado": None}
VERIFICAR_A_CADA = 6 * 3600  # segundos


def _git(*args, timeout=30):
    r = subprocess.run(["git", *args], cwd=RAIZ, capture_output=True, text=True, encoding="utf-8",
                       errors="replace", timeout=timeout,
                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    return r.stdout.strip() if r.returncode == 0 else None


def verificar_atualizacao():
    """Confere no GitHub se há commits novos (git fetch). Sem git ou sem internet, não mostra nada."""
    try:
        if not (RAIZ / ".git").exists() or not shutil.which("git") or not _git("rev-parse", "@{u}"):
            ATUALIZACAO.update(git=False)
            return
        _git("fetch", "--quiet", timeout=60)
        log = _git("log", "HEAD..@{u}", "--format=%h|%cd|%s", "--date=format:%d/%m") or ""
        novidades = [dict(zip(("id", "data", "texto"), l.split("|", 2))) for l in log.splitlines() if l]
        ATUALIZACAO.update(
            git=True, novidades=novidades, remoto=_git("rev-parse", "@{u}"),
            alterados=bool(_git("status", "--porcelain", "--untracked-files=no")),
            verificado=datetime.now().strftime("%d/%m %H:%M"))
    except (OSError, subprocess.SubprocessError):
        ATUALIZACAO.update(git=False)


_spec_tc = importlib.util.spec_from_file_location("titulos_canal", RAIZ / "pipeline" / "titulos_canal.py")
titulos_canal = importlib.util.module_from_spec(_spec_tc)
_spec_tc.loader.exec_module(titulos_canal)
SINCRONIA = {}  # última sincronização dos títulos do canal


def radar_diario():
    """Roda o radar sozinho uma vez por dia (não usa o Claude). Desligue com
    "radarAutomatico": false em dados/canal.json."""
    time.sleep(15)
    while True:
        canal = canal_cfg.carregar(obrigatorio=False)
        # títulos já publicados no canal (para o Claude não repetir perguntas), 1x por dia
        hoje_txt = datetime.now().strftime("%Y-%m-%d")
        if canal and canal.get("youtube") and SINCRONIA.get("dia") != hoje_txt:
            try:
                entraram, total = titulos_canal.sincronizar(canal["youtube"])
                SINCRONIA.update(dia=hoje_txt, total=total, novos=entraram, erro=None)
            except Exception as e:  # sem internet ou link errado: tenta de novo depois
                SINCRONIA.update(erro=str(e)[:120])
        hoje = RADAR / f"{datetime.now():%Y-%m-%d}.md"
        if canal and canal.get("radarAutomatico", True) and not hoje.exists() and not TAREFA.rodando:
            TAREFA.iniciar("radar", "radar", [sys.executable, "-I", "-u", "pipeline/radar.py"])
        time.sleep(3600)


def lembrete_medir():
    """True quando já dá para medir: há vídeo publicado (marcado no painel) há 7+ dias
    e nenhuma medição nos últimos 14 dias."""
    datas = []
    for d in ler_json(PUBLICADOS, {}).values():
        try:
            datas.append(datetime.strptime(d, "%d/%m/%Y"))
        except (TypeError, ValueError):
            pass
    if not datas or (datetime.now() - min(datas)).days < 7:
        return False
    medicoes = list((RAIZ / "dados" / "medicoes").glob("*.md"))
    if medicoes and (datetime.now() - datetime.fromtimestamp(max(m.stat().st_mtime for m in medicoes))).days < 14:
        return False
    return True


def vigiar_atualizacoes():
    while True:
        verificar_atualizacao()
        time.sleep(VERIFICAR_A_CADA)


_spec_canal = importlib.util.spec_from_file_location("canal", RAIZ / "pipeline" / "canal.py")
canal_cfg = importlib.util.module_from_spec(_spec_canal)
_spec_canal.loader.exec_module(canal_cfg)


# ---------------------------------------------------------------- Claude (pedir tema pelo painel)
IDEIAS = RAIZ / "dados" / "ultimas-ideias.json"


_spec_cli = importlib.util.spec_from_file_location("claude_cli", RAIZ / "pipeline" / "claude_cli.py")
claude_cli = importlib.util.module_from_spec(_spec_cli)
_spec_cli.loader.exec_module(claude_cli)
ler_env = claude_cli.ler_env
achar_claude = claude_cli.achar_claude


def comando_claude(ferramentas):
    exe = achar_claude()
    if not exe:
        return None
    modelo = ler_env().get("CLAUDE_MODELO", "sonnet")
    return [exe, "-p", "--output-format", "stream-json", "--verbose", "--model", modelo,
            "--allowedTools", *ferramentas]


def descricao_canal():
    """Contexto do canal (dados/canal.json) que vai no começo de todo pedido ao Claude."""
    c = canal_cfg.carregar(obrigatorio=False) or {}
    sobre = f" ({c['descricao']})" if c.get("descricao") else ""
    return (f'Você trabalha para o canal de YouTube "{c.get("nome", "")}", categoria '
            f'"{c.get("categoria", "")}"{sobre}. Vídeos em {lingua_canal()}, narrados por voz '
            "sintética sobre clipes do Pexels. A pasta atual é o projeto que gera os vídeos. "
            "Todo tema precisa ser da categoria do canal.")


def lingua_canal():
    """Língua dos vídeos, por extenso (ex.: 'inglês (Estados Unidos)')."""
    return canal_cfg.idioma(canal_cfg.carregar(obrigatorio=False))["lingua"]


APRENDIZADOS = ("Se existir, leia dados/aprendizados.md (o que funciona no canal) e siga as seções "
                "\"Regras do canal\" (tirada dos números reais do canal) e \"Minhas regras\" (escrita pela dona "
                "do canal; vale mais que as outras). Leia também dados/videos-do-canal.json "
                "(todos os vídeos já publicados, com views) e historico.json, se existirem.")

PROMPT_IDEIAS = """{canal}

{aprendizados}

Pedido: {pedido}
{sinais}Formato desejado: {formato}

Sugira 3 ângulos diferentes para esse vídeo. Regras:
- Só temas da categoria do canal.
- Nunca repita uma pergunta que já está em dados/videos-do-canal.json ou historico.json (o vídeo repetido
  rende bem menos). O mesmo animal pode voltar, desde que com um fato ou pergunta diferente.
- Os 3 ângulos com formatos de título DIFERENTES entre si (ex.: afirmação surpreendente, comparação,
  verdade ou mito, pergunta). No máximo 1 deles começando com "Por que". 1 ou 2 palavras em MAIÚSCULA,
  até 70 caracteres. Respeite o que as Regras do canal disserem sobre formatos que rendem pouco.
- Duração: siga as Regras do canal; na dúvida, Short de até 60 s ("curto" ou "padrao").
- O gancho é a primeira frase da narração: abre a curiosidade sem entregar a resposta.
- Só fatos verdadeiros e conhecidos (serão conferidos depois).
- Escreva titulo, gancho e resumo em {lingua} (a língua dos vídeos); "porque" pode ser em português.
- Short: duracao "curto" (30-45 s, um fato), "padrao" (50-65 s) ou "longo" (75-120 s).
  Vídeo longo (horizontal, lista/contagem com capítulos que viram Shorts): duracao "video".
- Em "assuntos", ponha os 1 a 3 assuntos que PRECISAM aparecer na tela (ex.: num "galgo x cavalo", os dois).
  O app confere se o Pexels e o Pixabay têm vídeos deles. "busca": 2 buscas em inglês; "termos": a palavra em
  inglês que identifica o assunto na descrição do vídeo (nome comum, nunca o científico; não use um termo
  genérico como "dog" se o vídeo é sobre uma raça). Prefira assuntos comuns em bancos de vídeo.

Responda SOMENTE com JSON válido, sem nenhum texto antes ou depois, neste formato:
{{"angulos": [{{"titulo": "...", "formato": "short ou longo", "duracao": "...", "gancho": "...", "resumo": "o que o vídeo conta, em 1-2 frases", "porque": "por que deve funcionar no canal", "assuntos": [{{"nome": "nome em português", "busca": ["...", "..."], "termos": ["..."]}}]}}]}}
"""

PROMPT_ROTEIRO = """{canal}

Escreva o roteiro deste vídeo:
{angulo}
{obs}
Passos:
0. Confira em dados/videos-do-canal.json (se existir) que essa pergunta ainda não foi publicada no canal;
   se já foi, mude o ângulo (outro fato do mesmo animal) e ajuste o título.
1. Leia COMO-USAR.md, dados/canal.json, dados/aprendizados.md (se existir; siga as "Regras do canal",
   inclusive a duração, e as "Minhas regras") e o modelo de roteiro:
   {modelo}. Use exatamente a mesma estrutura de campos do modelo.
2. Confira os fatos principais com WebSearch. Se um fato não se confirmar, troque por outro verdadeiro.
   Coloque as fontes em publicacao.fontes.
3. "animal" (o assunto principal do vídeo, mesmo que não seja um animal), "busca" e "exigir"/"evitar"
   em inglês: são usados para achar clipes no Pexels, e a palavra precisa aparecer nos endereços dos
   vídeos. Em "exigir", use só palavras que não pertencem a outro assunto (ex.: camarão-louva-a-deus =
   ["shrimp"], nunca "mantis", que traria o inseto). Use o nome comum que os bancos de vídeo usam, não o
   científico ou regional: jacaré = "alligator"/"crocodile" (o Pexels quase nunca escreve "caiman"), onça-preta = "black panther";
   na dúvida, ponha os dois em "exigir". Escolha assuntos que existam em vídeo de banco de
   imagens (nada de jogos, filmes, marcas ou pessoas famosas). Todo o resto (narração, tituloTela,
   título, descrição, hashtags, títulos dos capítulos) em {lingua}.
   Números e medidas: use o valor exato da fonte; na dúvida, deixe o número de fora.
4. Siga as regras de dados/aprendizados.md, se existir: não entregue a resposta nos primeiros 10 s,
   guarde o fato mais forte para o fim, frases curtas e faladas.
4b. {animacoes}
4c. Número simples (sem escala nem comparação) que merece destaque: em vez de "manim", pode usar o campo
   "grafico" (aparece por cima dos clipes; no máximo 2 por vídeo):
   número contando: {{"tipo": "numero", "valor": 80, "sufixo": " km/h", "rotulo": "velocidade do soco"}}
   comparação: {{"tipo": "comparacao", "rotulo": "comprimento", "unidade": "m",
                "itens": [{{"nome": "Humano", "valor": 1.7}}, {{"nome": "Baleia-azul", "valor": 30}}]}}
   (rótulos e nomes na língua do vídeo; números exatos da fonte; o último item da comparação fica destacado).
5. Salve em roteiros/<slug>.json. Slug curto, minúsculas, sem acento, com hífens, e que ainda não exista
   na pasta roteiros/.
6. Não rode o gerador de vídeo nem nenhum outro comando.

No final, responda SOMENTE com JSON: {{"slug": "..."}}
"""


ANIMACOES_MANIM = """Animações Manim (você decide se ajudam): uma cena animada ocupa a tela inteira no lugar
   dos clipes daquele trecho. Use SÓ onde um desenho explica melhor do que a filmagem: comparação de
   tamanho/peso/velocidade entre coisas, um número marcante que pede escala (velocidade, força,
   temperatura), uma linha do tempo, ou uma proporção/porcentagem. Se o texto não tiver nada disso, não use.
   No máximo 2 por Short (até 4 no vídeo longo); nunca no primeiro trecho (o gancho precisa da imagem do
   animal) nem em dois trechos seguidos. Números exatos do texto/da fonte; textos curtos, na língua do vídeo.
   No trecho escolhido, acrescente o campo "manim" em um destes formatos:
   comparacao (2 a 4 itens, do menor para o destaque, que fica por último):
     {"tipo": "comparacao", "rotulo": "Comprimento", "unidade": "m",
      "itens": [{"nome": "Pessoa", "valor": 1.7}, {"nome": "Ônibus", "valor": 12}, {"nome": "T-rex", "valor": 12.3}]}
   numero ("maximo" = fim da escala e "marca" = referência; os dois são opcionais):
     {"tipo": "numero", "valor": 20, "sufixo": " km/h", "rotulo": "Velocidade máxima do T-rex",
      "maximo": 40, "marca": {"nome": "Pessoa correndo", "valor": 25}}
   linha_do_tempo ("anos" = quanto tempo atrás):
     {"tipo": "linha_do_tempo", "unidade": "milhões de anos", "conclusao": "frase curta de fechamento",
      "eventos": [{"rotulo": "Estegossauro", "anos": 150}, {"rotulo": "T-rex", "anos": 66}, {"rotulo": "Hoje", "anos": 0}]}
   proporcao (valor em %):
     {"tipo": "proporcao", "valor": 66, "rotulo": "dos neurônios ficam nos braços"}
   Num trecho com "manim", não use "grafico". O trecho continua com "busca"/"exigir" (servem de reserva)."""

SEM_ANIMACOES = 'Animações: a pessoa pediu para não usar. Não acrescente "manim" nem "grafico"; ponha "animacoes": false no topo do JSON.'


PROMPT_PRONTO = """{canal}

A pessoa JÁ ESCREVEU o roteiro e quer que ele vire vídeo do jeito que está.
Roteiro da pessoa (entre as linhas ====):
====
{texto}
====
Formato: {formato}

Passos:
1. Leia o modelo de roteiro {modelo} e use exatamente a mesma estrutura de campos.
2. Narração ("texto" de cada trecho): use EXATAMENTE as palavras da pessoa, na mesma ordem. Não corrija,
   não resuma, não troque palavras e não acrescente nada (nem chamada para seguir o canal). Só divida em
   trechos de 1 a 3 frases (cada trecho vira uma cena). Pode tirar apenas o que claramente não é para
   ser falado: marcações como "[cena: ...]", "(pausa)", "Narrador:", emojis soltos.
   {regra_formato}
3. "animal" (o assunto principal, mesmo que não seja um animal), "busca" e "exigir"/"evitar" em inglês:
   servem para achar clipes no Pexels/Pixabay, e a palavra precisa aparecer nos endereços dos vídeos.
   Em "exigir", só palavras que não pertencem a outro assunto, com o nome comum que os bancos de vídeo
   usam (jacaré = "alligator"/"crocodile", não "caiman"; onça-preta = "panther"; na dúvida, os dois). Se o assunto costuma vir como brinquedo,
   desenho ou estátua (ex.: dinossauro), ponha "toy", "cartoon", "child" em "evitar".
4. Crie "tituloTela", "duracao" (pelo tamanho do texto: "curto" até ~45 s, "padrao" até ~65 s, "longo"
   acima disso; vídeo longo = "video") e "publicacao" (titulo, descricao, hashtags) na língua do roteiro,
   seguindo as "Regras do canal" e as "Minhas regras" de dados/aprendizados.md, se existir, para o título e as hashtags.
   "fontes": as que a pessoa citou no texto; senão, lista vazia.
5. No topo do JSON: "voz": "{voz}" e "formato": "{formato_json}".
5b. {animacoes}
6. Se algum fato do texto parecer errado ou muito duvidoso, NÃO mude o texto: anote em "avisos"
   (frases curtas, em português, dizendo qual trecho e por quê). Sem pesquisar na internet.
7. Salve em roteiros/<slug>.json. Slug curto, minúsculas, sem acento, com hífens, e que ainda não
   exista na pasta roteiros/.
8. Não rode o gerador de vídeo nem nenhum outro comando.

No final, responda SOMENTE com JSON: {{"slug": "...", "avisos": ["..."]}}
"""


PROMPT_TEMAS = """{canal}

Crie a lista de temas que o radar de tendências vai acompanhar para este canal.
Salve em {arquivo} uma lista JSON com 80 a 120 itens, neste formato (veja dados/temas/animais.json):
{{"pt": "nome em {lingua}, minúsculo (o campo se chama pt mesmo se a língua for outra)",
"en": "nome em inglês", "wiki_{wiki}": "título exato do artigo na Wikipedia em {lingua}",
"wiki_en": "título exato na Wikipedia em inglês", "grupo": "subgrupo curto",
"busca": ["termos em {lingua} para achar o tema em manchetes, com plural; nada de palavras com outro
sentido comum (ex.: em português, 'leão' também é a Receita Federal)"]}}
Temas concretos e populares, que têm artigo na Wikipedia e aparecem em notícias, variados dentro da categoria.
Não rode nenhum comando.

No final responda SOMENTE com JSON:
{{"buscasNoticias": ["5 ou 6 buscas curtas em {lingua} para o Google Notícias trazer novidades da categoria"],
 "buscasYoutube": ["5 buscas em {lingua} que achem vídeos da categoria no YouTube"]}}
"""


def ao_terminar_temas(arquivo):
    def tratar(resposta):
        temas = json.loads((RAIZ / arquivo).read_text(encoding="utf-8"))
        if not isinstance(temas, list) or len(temas) < 10 or not all("pt" in t and "busca" in t for t in temas):
            raise ValueError("a lista de temas veio incompleta")
        buscas = extrair_json(resposta)
        cfg = canal_cfg.carregar()
        for chave in ("buscasNoticias", "buscasYoutube"):
            if isinstance(buscas.get(chave), list) and buscas[chave]:
                cfg["radar"][chave] = [str(b) for b in buscas[chave]][:8]
        cfg["radar"]["temas"] = arquivo
        canal_cfg.salvar(cfg)
        return {"temas": len(temas)}
    return tratar


def extrair_json(texto):
    ini, fim = texto.find("{"), texto.rfind("}")
    if ini < 0 or fim < ini:
        raise ValueError("a resposta não trouxe JSON")
    return json.loads(texto[ini : fim + 1])


def conferir_imagens(assuntos):
    """Quantos clipes aproveitáveis existem de cada assunto (pipeline/conferir_imagens.py).
    Devolve [{"nome", "clipes"}] na mesma ordem, ou None se não deu para conferir (isso nunca trava as ideias)."""
    if not assuntos:
        return None
    try:
        r = subprocess.run([sys.executable, "-I", "pipeline/conferir_imagens.py"], cwd=RAIZ,
                           input=json.dumps(assuntos).encode("utf-8"), capture_output=True, timeout=120,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        contagem = json.loads(r.stdout.decode("utf-8"))
        return contagem if len(contagem) == len(assuntos) else None
    except (OSError, subprocess.SubprocessError, ValueError):
        return None


def assuntos_do_angulo(angulo):
    """Os assuntos que o Claude informou, só com o que veio no formato certo."""
    saida = []
    lista = angulo.get("assuntos")
    for a in lista if isinstance(lista, list) else []:
        if not isinstance(a, dict):
            continue
        busca, termos = ([str(x).strip() for x in a.get(k) or [] if str(x).strip()]
                         if isinstance(a.get(k), list) else [] for k in ("busca", "termos"))
        if busca and termos:
            saida.append({"nome": str(a.get("nome") or termos[0]), "busca": busca[:2], "termos": termos[:4]})
    return saida[:3]


def conferir_angulos(angulos):
    """Põe em cada ângulo "imagens": [{"nome", "clipes"}], para o painel avisar antes de escrever o roteiro."""
    por_angulo = [assuntos_do_angulo(a) for a in angulos]
    contagem = conferir_imagens([s for lista in por_angulo for s in lista])
    if contagem is None:
        return
    resto = iter(contagem)
    for a, lista in zip(angulos, por_angulo):
        a["imagens"] = [next(resto) for _ in lista]


def avisos_de_imagens(roteiro):
    """Assuntos do roteiro pronto que não têm nenhum clipe (o roteiro pode ter mudado as palavras da ideia)."""
    grupos = {}
    for cap in roteiro.get("capitulos") or [roteiro]:
        for seg in cap.get("segmentos", []):
            animal = cap.get("animal") or roteiro.get("animal")
            termos = seg.get("exigir") or ([animal] if animal else seg.get("busca"))
            if not termos or not seg.get("busca") or seg.get("manim"):
                continue
            g = grupos.setdefault(tuple(sorted(termos)), {"nome": ", ".join(termos), "busca": [], "termos": termos,
                                                          "evitar": seg.get("evitar") or cap.get("evitar") or []})
            g["busca"] += [b for b in seg["busca"] if b not in g["busca"]]
    contagem = conferir_imagens(list(grupos.values())) or []
    return [f"Não achei nenhum vídeo de \"{c['nome']}\" no Pexels nem no Pixabay. O vídeo pode dar erro ou "
            "mostrar outra coisa nesse trecho: melhor escolher outro tema."
            for c in contagem if c["clipes"] == 0]


def ao_terminar_ideias(pedido, formato):
    def tratar(resposta):
        dados = extrair_json(resposta)
        angulos = [a for a in dados.get("angulos", []) if a.get("titulo")]
        if not angulos:
            raise ValueError("nenhum ângulo na resposta")
        TAREFA.etapa = "Conferindo se há imagens"
        conferir_angulos(angulos)
        salvo = {"pedido": pedido, "formato": formato, "data": datetime.now().strftime("%d/%m %H:%M"),
                 "angulos": angulos}
        IDEIAS.write_text(json.dumps(salvo, ensure_ascii=False, indent=1), encoding="utf-8")
        return salvo
    return tratar


def ao_terminar_roteiro(sem_shorts=False):
    def tratar(resposta):
        slug = str(extrair_json(resposta).get("slug", ""))
        arq = ROTEIROS / f"{slug}.json"
        if not NOME_SEGURO.match(slug) or not arq.exists():
            raise ValueError(f"o roteiro '{slug}' não foi salvo")
        r = json.loads(arq.read_text(encoding="utf-8"))
        if not r.get("publicacao", {}).get("titulo") or not (r.get("segmentos") or r.get("capitulos")):
            raise ValueError("o roteiro salvo está incompleto")
        if sem_shorts and any("short" in c for c in r.get("capitulos", [])):
            for c in r["capitulos"]:
                c.pop("short", None)  # a pessoa pediu só o vídeo longo
            arq.write_text(json.dumps(r, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        TAREFA.etapa = "Conferindo se há imagens"
        TAREFA.avisos = avisos_de_imagens(r)
        return {"slug": slug}
    return tratar


def ao_terminar_pronto(voz, formato, animacoes=True):
    """Confere o roteiro que o Claude montou e já encadeia a geração do vídeo."""
    def tratar(resposta):
        dados = extrair_json(resposta)
        slug = str(dados.get("slug", ""))
        arq = ROTEIROS / f"{slug}.json"
        if not NOME_SEGURO.match(slug) or not arq.exists():
            raise ValueError(f"o roteiro '{slug}' não foi salvo")
        r = json.loads(arq.read_text(encoding="utf-8"))
        if not r.get("publicacao", {}).get("titulo") or not (r.get("segmentos") or r.get("capitulos")):
            raise ValueError("o roteiro salvo está incompleto")
        r["voz"], r["formato"] = voz, formato  # garante o que a pessoa escolheu
        if not animacoes:
            r["animacoes"] = False
        if formato == "longo":
            for c in r.get("capitulos", []):
                c.pop("short", None)  # o texto é da pessoa: nada de Shorts extras
        avisos = [str(a)[:300] for a in (dados.get("avisos") or []) if str(a).strip()][:6]
        r["avisos"] = avisos
        arq.write_text(json.dumps(r, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        cmd = [sys.executable, "-I", "-u", "pipeline/gerar_video.py", f"roteiros/{slug}.json"]
        return {"slug": slug, "avisos": avisos, "seguir": {"tipo": "gerar", "alvo": slug, "comando": cmd}}
    return tratar


def vozes_do_canal():
    lng = canal_cfg.idioma(canal_cfg.carregar(obrigatorio=False))
    return lng["vozes"], lng["amostra"]


AMOSTRAS = RAIZ / "trabalho" / "vozes"


def amostra_de_voz(voz):
    """mp3 curto com a voz, para a pessoa ouvir antes de escolher (fica guardado em trabalho/vozes)."""
    vozes, frase = vozes_do_canal()
    if voz not in {v["id"] for v in vozes}:
        return None
    arq = AMOSTRAS / f"{voz}.mp3"
    if arq.exists() and arq.stat().st_size > 1500:
        return arq
    AMOSTRAS.mkdir(parents=True, exist_ok=True)
    for _ in range(3):  # o serviço de voz às vezes falha; tenta de novo
        subprocess.run([sys.executable, "-I", "-m", "edge_tts", "--voice", voz, "--text", frase,
                        "--write-media", str(arq)], capture_output=True, timeout=60,
                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        if arq.exists() and arq.stat().st_size > 1500:
            return arq
        time.sleep(1.5)
    return None


# ---------------------------------------------------------------- sons relaxantes
SONS_RELAX = {"chuva_fraca": "Chuva fraca", "chuva_media": "Chuva", "vento_passaros": "Vento e pássaros",
              "vento": "Vento", "ondas_mar": "Ondas do mar", "riacho": "Riacho", "fogueira": "Fogueira",
              "noite_grilos": "Noite com grilos"}
DURACOES_RELAX = (30, 60, 120, 180)  # minutos
AMOSTRAS_SONS = RAIZ / "trabalho" / "sons"
RELAX = RAIZ / "relax"

PROMPT_RELAX = """{canal}

Vamos publicar um vídeo longo de SONS RELAXANTES (sem narração): {duracao}. As imagens são paisagens
de natureza do Pexels.
{sons}
{ideia}{pesquisa}
Escreva os textos na língua do canal ({lingua}), pensando em quem procura no YouTube um som para dormir,
estudar ou relaxar. Títulos desse nicho são diretos: o som, a duração e o uso
(ex.: "Chuva fraca para dormir 🌧️ 3 horas de som relaxante"). Nada de clickbait ou promessa médica.

Responda SOMENTE com JSON válido, sem nenhum texto antes ou depois:
{{"sons": ["ids dos sons, na ordem em que tocam"],
  "porque": "1 frase: por que esses sons e esse título (o que a pesquisa mostrou)",
  "slug": "minusculas-com-hifen-curto (ex.: chuva-para-dormir-3h)",
  "tituloTela": "2 a 4 palavras em MAIÚSCULAS para a thumbnail",
  "titulos": ["nome curto de cada parte, na ordem dos sons (vira capítulo na descrição)"],
  "publicacao": {{"titulo": "até 90 caracteres, com 1 emoji",
                  "descricao": "2 a 3 frases calmas: o que a pessoa vai ouvir e para que serve",
                  "hashtags": ["12 a 15 hashtags sem #, na língua do canal"]}}}}"""


def prompt_relax(lista_sons, minutos, ideia=""):
    """Pedido ao Claude para os textos (e, sem sons marcados, a escolha dos sons) do vídeo relaxante."""
    duracao = f"{minutos // 60} hora{'s' if minutos >= 120 else ''}" if minutos >= 60 else f"{minutos} minutos"
    ideia = ideia.strip()[:300]
    disponiveis = "; ".join(f'"{k}" = {v}' for k, v in SONS_RELAX.items())
    if lista_sons:
        sons = ("Sons escolhidos pela pessoa, nesta ordem (cada um ocupa uma parte igual do tempo): "
                + ", ".join(SONS_RELAX[s] for s in lista_sons) + f'. Devolva em "sons" estes ids: '
                + json.dumps(lista_sons) + ".")
    else:
        sons = (f"A pessoa deixou você escolher os sons. Disponíveis: {disponiveis}. Escolha de 1 a 3, na "
                "ordem em que devem tocar (cada um ocupa uma parte igual do tempo), o que combinar melhor "
                "com o uso do vídeo (ex.: dormir pede sons constantes e suaves; meditar e estudar, sons "
                "calmos e sem mudanças bruscas).")
    pesquisa = ("Antes de escrever, faça 1 ou 2 buscas rápidas (WebSearch) sobre os vídeos de sons mais "
                "vistos no YouTube para esse uso (ex.: \"som para meditar\", \"chuva para meditar 1 hora\"): "
                "que palavras os títulos usam e que sons aparecem. Use isso no título" +
                (" e na escolha dos sons." if not lista_sons else ".") + "\n")
    prompt = PROMPT_RELAX.format(
        canal=descricao_canal(), duracao=duracao, lingua=lingua_canal(), sons=sons, pesquisa=pesquisa,
        ideia=(f"Uso/clima que a pessoa quer: {ideia}. O título, a descrição e a escolha dos sons precisam seguir "
               "esse uso (se ela disse meditar, o vídeo é para meditar, não para dormir).\n") if ideia else "")
    return prompt, duracao


def ao_terminar_relax(lista_sons, minutos):
    def tratar(resposta):
        dados = extrair_json(resposta)
        if not lista_sons:  # a pessoa deixou o Claude escolher
            escolhidos = [s for s in (dados.get("sons") or []) if s in SONS_RELAX]
            lista_sons[:] = list(dict.fromkeys(escolhidos))[:3] or ["chuva_fraca"]
        pub = dados.get("publicacao") or {}
        if not pub.get("titulo") or not pub.get("descricao"):
            raise ValueError("a resposta veio sem título ou descrição")
        slug = re.sub(r"[^a-z0-9-]", "", gv_hashtag_slug(str(dados.get("slug") or pub["titulo"])))[:50].strip("-")
        slug = slug or f"sons-relaxantes-{minutos}min"
        base, n = slug, 2
        while (SAIDA / slug).exists() or (RELAX / f"{slug}.json").exists():
            slug, n = f"{base}-{n}", n + 1
        textos = {"tituloTela": str(dados.get("tituloTela", ""))[:40], "titulos": dados.get("titulos") or [],
                  "publicacao": {"titulo": str(pub["titulo"])[:100], "descricao": str(pub["descricao"])[:1500],
                                 "hashtags": [str(h) for h in (pub.get("hashtags") or [])][:20]}}
        roteiro = modulo("relaxante").montar_roteiro(slug, lista_sons, minutos, textos)
        RELAX.mkdir(exist_ok=True)
        (RELAX / f"{slug}.json").write_text(json.dumps(roteiro, ensure_ascii=False, indent=2) + "\n",
                                            encoding="utf-8")
        cmd = [sys.executable, "-I", "-u", "pipeline/relaxante.py", f"relax/{slug}.json"]
        nomes = " → ".join(SONS_RELAX[s] for s in lista_sons)
        porque = str(dados.get("porque") or "").strip()[:300]
        info = [f"Sons: {nomes}. Título: {textos['publicacao']['titulo']}"] + ([porque] if porque else [])
        return {"slug": slug, "avisos": info, "seguir": {"tipo": "relax", "alvo": slug, "comando": cmd}}
    return tratar


def gv_hashtag_slug(texto):
    """'Chuva para dormir 3h' -> 'chuva-para-dormir-3h'."""
    sem_acento = unicodedata.normalize("NFKD", texto).encode("ascii", "ignore").decode().lower()
    return re.sub(r"[^a-z0-9]+", "-", sem_acento).strip("-")


_MODULOS = {}


def modulo(nome):
    """Carrega um módulo de pipeline/ só quando precisa (relaxante puxa numpy/scipy)."""
    if nome not in _MODULOS:
        spec = importlib.util.spec_from_file_location(nome, RAIZ / "pipeline" / f"{nome}.py")
        m = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(m)
        _MODULOS[nome] = m
    return _MODULOS[nome]


def amostra_de_som(som):
    """20 s do som (mp3), para ouvir antes de escolher (fica guardado em trabalho/sons)."""
    if som not in SONS_RELAX:
        return None
    arq = AMOSTRAS_SONS / f"{som}.mp3"
    if arq.exists() and arq.stat().st_size > 5000:
        return arq
    AMOSTRAS_SONS.mkdir(parents=True, exist_ok=True)
    wav = AMOSTRAS_SONS / f"{som}.wav"
    sem_janela = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    subprocess.run([sys.executable, "-I", "pipeline/sons.py", som, "20", str(wav)], cwd=RAIZ,
                   capture_output=True, timeout=120, creationflags=sem_janela)
    if not wav.exists():
        return None
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-i", str(wav), "-af",
                    "loudnorm=I=-24:TP=-3,afade=t=in:d=1,afade=t=out:st=18:d=2", "-b:a", "160k", str(arq)],
                   capture_output=True, timeout=60, creationflags=sem_janela)
    wav.unlink(missing_ok=True)
    return arq if arq.exists() else None


# ---------------------------------------------------------------- vídeo de código
CODIGOS = RAIZ / "codigo"  # roteiros dos vídeos de programação (fora de roteiros/, que é do canal principal)
LINGUAGENS = {"java": ("Java", "Main.java"), "python": ("Python", "main.py"),
              "javascript": ("JavaScript", "main.js"), "csharp": ("C#", "Program.cs"), "c": ("C", "main.c"),
              "outra": ("", "codigo.txt")}

PROMPT_CODIGO = """Você escreve roteiros de Shorts de programação para {canal} (em português do Brasil).
Estilo do canal: um trecho de código na tela, zoom no detalhe, a pergunta "você sabe o que isso faz?",
pausa para pensar e a explicação simples. Público: iniciantes.

{bloco_codigo}
O que ela quer ensinar: {conceito}

Leia exemplos/codigo-exemplo.json e responda com um roteiro na MESMA estrutura ("segmentos" com "texto" e
"acoes"), em JSON. {regra_codigo}
Regras:
1. 5 a 7 segmentos, 25 a 45 s de fala no total. Frases curtas e naturais, como alguém explicando para um amigo.
2. Ordem: (a) gancho curto + "digitar"; (b) "foco" no trecho do conceito; (c) a pergunta, com uma ação
   "pergunta" (texto curto, até ~30 caracteres) e "pausaDepois": true; (d) a explicação, com um "rotulo"
   (até ~18 caracteres, ex.: "i = i + 1") no mesmo trecho; (e) um exemplo do que acontece (pode usar
   outro "foco" e, se o programa imprime algo, "saida"); (f) "geral" + "fim" com uma chamada curta para
   seguir o canal.
3. "linha" começa em 1, e "trecho" precisa ser um pedaço EXATO daquela linha (copie os caracteres).
4. Na fala ("texto"), escreva os símbolos como se fala: "i mais mais", "menor que", "igual igual",
   "ponto", "abre parênteses"; nada de símbolo de código na fala. As palavras da linguagem (if, else, for,
   while, print, return, true, false, class, String...) ficam em INGLÊS, escritas como no código, sem
   traduzir nem aportuguesar ("o if", não "o se" nem "o íf"); a voz lê essas palavras com pronúncia de inglês.
   Para explicar o sentido, pode completar: "o if, que quer dizer se".
5. "saida" só se você tiver certeza da saída exata do programa; cada item de "linhas" é uma linha impressa
   (até 8). Se o programa não imprime nada, não use "saida".
6. Se o código tiver erro (não compila, ou não faz o que a pessoa disse), NÃO corrija: anote em "avisos"
   (frases curtas em português) e escreva o roteiro mesmo assim.
7. Nada de emoji nos textos da tela ("pergunta", "rotulo", "fim"); emoji só no título da publicação.
   "tituloTela": linguagem e assunto em MAIÚSCULAS (ex.: "JAVA · LAÇO FOR"). "arquivo": um nome de arquivo
   que combine com o código (ex.: "Contador.java").
8. "publicacao": "titulo" (até 70 caracteres, em forma de pergunta, com 1 emoji), "descricao" (2 a 3 frases
   explicando o conceito) e "hashtags": 3 a 4, sem #, SÓ do assunto, como as pessoas buscam em português
   (ex.: ["ifelse", "estruturacondicional", "condicionais"]); a mais buscada primeiro. Não ponha a linguagem
   nem as gerais (programacao, logicadeprogramacao...): o app acrescenta essas na ordem certa.
9. "slug": curto, minúsculas, sem acento, com hífens.
Responda SOMENTE com o JSON: {{"slug": "...", "tituloTela": "...", "arquivo": "...",{campo_codigo} "segmentos": [...],
"publicacao": {{...}}, "avisos": ["..."]}}"""

BLOCO_CODIGO_PESSOA = """Código da pessoa ({linguagem}), com o número de cada linha:
====
{numerado}
===="""
REGRA_CODIGO_PESSOA = 'Sem o campo "codigo": o app usa o código da pessoa exatamente como está.'
BLOCO_CODIGO_CLAUDE = """A pessoa NÃO mandou código: escreva você um programa em {linguagem} para ensinar o assunto."""
REGRA_CODIGO_CLAUDE = (
    'Inclua o campo "codigo" (o programa, com \\n entre as linhas). Ele precisa ser curto (4 a 14 linhas), '
    "com no máximo 45 caracteres por linha (é tela de celular; recuo de 4 espaços), completo, correto e "
    "que roda sem precisar de entrada do teclado. Nomes de variáveis em português, simples. Mostre o "
    "assunto do jeito mais claro para um iniciante e, de preferência, imprima algo (para usar \"saida\"). "
    "Os números de \"linha\" contam a partir da primeira linha desse código.")



PROMPT_CODIGO_IDEIAS = """Sugira 6 assuntos para Shorts de programação (30 a 45 s cada) em {linguagem}, para {canal}.
Formato do canal: um código curto na tela, zoom no detalhe, a pergunta "você sabe o que isso faz?" e a
explicação simples. Público: iniciantes e estudantes.
{pedido}Misture: 4 conceitos básicos (o que todo iniciante precisa entender) e 2 "pegadinhas" que até quem já
programa erra (ex.: comparar textos com ==, divisão inteira). Cada assunto cabe em um código de até 12 linhas.
Já feitos (não repita, nem com outras palavras): {feitos}
Responda SOMENTE com JSON:
{{"ideias": [{{"assunto": "curto, como a pessoa escreveria (ex.: diferença entre == e equals)",
"titulo": "pergunta curiosa para o título, até 60 caracteres",
"porque": "1 frase: por que esse vídeo prende quem assiste",
"nivel": "básico ou pegadinha"}}]}}"""


def ao_terminar_codigo_ideias(linguagem):
    def tratar(resposta):
        ideias = [i for i in (extrair_json(resposta).get("ideias") or []) if isinstance(i, dict) and i.get("assunto")]
        if not ideias:
            raise ValueError("a resposta não trouxe sugestões")
        return {"ideias": ideias[:8], "linguagem": linguagem}
    return tratar


def codigos_feitos():
    """Assuntos dos vídeos de código já feitos (para as sugestões não repetirem)."""
    feitos = []
    for arq in sorted(CODIGOS.glob("*.json")) if CODIGOS.exists() else []:
        r = ler_json(arq, {})
        feitos.append((r.get("publicacao") or {}).get("titulo") or arq.stem)
    return feitos


def rodar_python(codigo):
    """Roda um programa Python curto (até 5 s, sem teclado) e devolve (linhas impressas, erro ou None)."""
    try:
        r = subprocess.run([sys.executable, "-I", "-X", "utf8", "-c", codigo], capture_output=True, text=True, encoding="utf-8",
                           errors="replace", timeout=5, stdin=subprocess.DEVNULL, cwd=RAIZ / "trabalho",
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except subprocess.TimeoutExpired:
        return [], "demorou demais (laço infinito ou esperando o teclado?)"
    if r.returncode != 0:
        return [], (r.stderr.strip().splitlines() or ["erro"])[-1][:200]
    return [l.rstrip() for l in r.stdout.rstrip("\n").split("\n")] if r.stdout.strip() else [], None


PROMPT_CODIGO_LONGO = """Você escreve roteiros de VÍDEOS LONGOS de programação (deitados, 16:9) para {canal}, em português do Brasil.
Estilo do canal: um código na tela, zoom no detalhe, a pergunta "você sabe o que isso faz?", pausa para pensar
e a explicação simples. O vídeo longo é o mesmo estilo, dividido em capítulos. Público: iniciantes e estudantes.

Assunto: {conceito}
Linguagem: {linguagem}
{referencia}
Leia exemplos/codigo-longo-exemplo.json e responda com um roteiro na MESMA estrutura, em JSON.
Regras:
1. 4 a 6 capítulos, do mais simples ao mais avançado, com 5 a 9 minutos de fala no total. Cada capítulo tem
   "titulo" (2 a 4 palavras), "arquivo" (nome de arquivo que combine), "codigo" e "segmentos" (6 a 12).
2. "codigo" de cada capítulo: um programa completo e correto, de 4 a 16 linhas, com no máximo 60 caracteres por
   linha (recuo de 4 espaços), que roda sem entrada do teclado, com nomes de variáveis em português. Cada
   capítulo mostra uma coisa nova; de preferência, imprime algo (para usar "saida").
3. Em cada capítulo: "digitar" no primeiro segmento; "foco" nos trechos que a fala explica; pelo menos uma
   "pergunta" (texto curto, até ~30 caracteres, com "pausaDepois": true no mesmo segmento) e um "rotulo" (até
   ~18 caracteres); "saida" só com a saída EXATA do programa (até 8 linhas); "geral" para voltar ao código todo.
4. O primeiro capítulo começa com um gancho (por que esse assunto importa); o último termina com um resumo
   e uma ação "fim" (chamada curta para se inscrever).
5. "linha" começa em 1 dentro do código daquele capítulo, e "trecho" precisa ser um pedaço EXATO da linha.
6. Na fala ("texto"), escreva os símbolos como se fala ("i mais mais", "menor que", "igual igual"); nada de
   símbolo de código na fala. As palavras da linguagem (if, else, for, while, print, return, true, false,
   class, String...) ficam em INGLÊS, como no código, sem traduzir nem aportuguesar ("o if", não "o se");
   para explicar o sentido, pode completar: "o if, que quer dizer se". Frases curtas e naturais.
7. Nada de emoji nos textos da tela ("pergunta", "rotulo", "fim").
8. "tituloTela": linguagem e assunto em MAIÚSCULAS (ex.: "JAVA · LAÇOS"). "capa": 2 a 4 palavras para a
   thumbnail (ex.: "LAÇOS EM JAVA"). "capaLinha": a linha do código do 1º capítulo que melhor mostra o assunto.
9. "publicacao": "titulo" (até 70 caracteres, com 1 emoji, promessa clara ou pergunta), "descricao" (3 a 5 frases
   sobre o que a pessoa vai aprender) e "hashtags": 3 a 5, sem #, SÓ do assunto, como as pessoas buscam em
   português (ex.: ["listas", "listasempython", "estruturadedados"]); a mais buscada primeiro. Não ponha a
   linguagem nem as gerais (programacao, logicadeprogramacao...): o app acrescenta essas na ordem certa.
10. Se algo do pedido estiver errado ou confuso, anote em "avisos" (frases curtas em português).
11. "slug": curto, minúsculas, sem acento, com hífens.
Responda SOMENTE com o JSON: {{"slug": "...", "tituloTela": "...", "capa": "...", "capaLinha": 2,
"capitulos": [{{"titulo": "...", "arquivo": "...", "codigo": "...", "segmentos": [...]}}],
"publicacao": {{...}}, "avisos": ["..."]}}"""

ACOES_CODIGO = ("digitar", "foco", "pergunta", "rotulo", "saida", "geral", "fim")


def normalizar_codigo(codigo):
    return str(codigo or "").replace("\r\n", "\n").replace("\t", "    ").strip("\n")


def conferir_segmentos(segmentos, codigo, linguagem, avisos, nome=""):
    """Limpa as ações de um código: cada destaque precisa existir no código (se a linha veio errada, procura
    o trecho), tira emoji dos textos da tela e, em Python, roda o código e põe a saída de verdade no terminal."""
    linhas = codigo.split("\n")
    for s in segmentos:
        boas = []
        for a in s.get("acoes") or []:
            if not isinstance(a, dict) or a.get("tipo") not in ACOES_CODIGO:
                continue
            if a["tipo"] in ("foco", "rotulo"):
                trecho = str(a.get("trecho") or "")
                try:
                    n = int(a.get("linha") or 0)
                except (TypeError, ValueError):
                    n = 0
                if not (1 <= n <= len(linhas) and trecho and trecho in linhas[n - 1]):
                    achou = next((i + 1 for i, l in enumerate(linhas) if trecho and trecho in l), None)
                    if not achou:
                        continue
                    a["linha"] = achou
            if isinstance(a.get("texto"), str):  # emoji na tela do código sai como contorno
                a["texto"] = re.sub(r"[\U0001F000-\U0001FAFF☀-➿️]", "", a["texto"]).strip()
            boas.append(a)
        s["acoes"] = boas
    if segmentos and not any(a["tipo"] == "digitar" for s in segmentos for a in s["acoes"]):
        segmentos[0]["acoes"].insert(0, {"tipo": "digitar"})
    if linguagem == "python":  # roda o código: o terminal do vídeo mostra a saída de verdade
        (RAIZ / "trabalho").mkdir(exist_ok=True)
        real, erro = rodar_python(codigo)
        if erro:
            avisos.append(f"O código{(' de ' + nome) if nome else ''} deu erro ao rodar: {erro}")
        for s in segmentos:
            for a in list(s["acoes"]):
                if a["tipo"] != "saida":
                    continue
                if erro or not real or len(real) > 8:
                    s["acoes"].remove(a)  # sem saída confiável para mostrar
                elif a.get("linhas") != real:
                    a["linhas"] = real


def slug_livre(r, pub):
    slug = re.sub(r"[^a-z0-9-]", "", gv_hashtag_slug(str(r.get("slug") or pub["titulo"])))[:50].strip("-") or "codigo"
    base, k = slug, 2
    while (SAIDA / slug).exists() or (CODIGOS / f"{slug}.json").exists():
        slug, k = f"{base}-{k}", k + 1
    return slug


def publicacao_codigo(pub, max_tags=10):
    return {"titulo": str(pub["titulo"])[:100], "descricao": str(pub.get("descricao", ""))[:1500],
            "hashtags": [str(h) for h in (pub.get("hashtags") or [])][:max_tags]}


def salvar_e_seguir(roteiro, avisos):
    CODIGOS.mkdir(exist_ok=True)
    slug = roteiro["slug"]
    (CODIGOS / f"{slug}.json").write_text(json.dumps(roteiro, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    cmd = [sys.executable, "-I", "-u", "pipeline/gerar_codigo.py", f"codigo/{slug}.json"]
    return {"slug": slug, "avisos": avisos, "seguir": {"tipo": "codigo", "alvo": slug, "comando": cmd}}


def ao_terminar_codigo(codigo, linguagem, voz, marca, fixas=()):
    """Short: confere o roteiro do Claude e já encadeia o vídeo.
    codigo=None: o Claude escreveu o código (modo "só o assunto")."""
    def tratar(resposta):
        nonlocal codigo
        r = extrair_json(resposta)
        if codigo is None:
            codigo = normalizar_codigo(r.get("codigo"))
            ls = codigo.split("\n")
            if len(codigo.strip()) < 10 or len(ls) > 25 or max(len(l) for l in ls) > 80:
                raise ValueError("o código que o Claude escreveu veio vazio ou grande demais; tente de novo")
        segmentos = [s for s in (r.get("segmentos") or []) if isinstance(s, dict) and str(s.get("texto", "")).strip()]
        pub = r.get("publicacao") or {}
        if len(segmentos) < 3 or not pub.get("titulo"):
            raise ValueError("o roteiro veio incompleto")
        avisos = [str(a)[:300] for a in (r.get("avisos") or []) if str(a).strip()][:6]
        conferir_segmentos(segmentos, codigo, linguagem, avisos)
        nome, arquivo = LINGUAGENS.get(linguagem, LINGUAGENS["outra"])
        roteiro = {
            "slug": slug_livre(r, pub), "formato": "short", "linguagem": linguagem, "voz": voz,
            "arquivo": str(r.get("arquivo") or arquivo)[:40], "tituloTela": str(r.get("tituloTela") or nome.upper())[:40],
            "marca": marca.upper(), "hashtagsCanal": list(fixas), "codigo": codigo, "segmentos": segmentos,
            "publicacao": publicacao_codigo(pub), "avisos": avisos,
        }
        return salvar_e_seguir(roteiro, avisos)
    return tratar


def ao_terminar_codigo_longo(linguagem, voz, marca, fixas=()):
    """Vídeo longo: confere cada capítulo (código, destaques, saída) e já encadeia o vídeo."""
    def tratar(resposta):
        r = extrair_json(resposta)
        pub = r.get("publicacao") or {}
        avisos = [str(a)[:300] for a in (r.get("avisos") or []) if str(a).strip()][:6]
        nome, arquivo = LINGUAGENS.get(linguagem, LINGUAGENS["outra"])
        capitulos = []
        for cap in r.get("capitulos") or []:
            if not isinstance(cap, dict):
                continue
            codigo = normalizar_codigo(cap.get("codigo"))
            ls = codigo.split("\n")
            segmentos = [s for s in (cap.get("segmentos") or [])
                         if isinstance(s, dict) and str(s.get("texto", "")).strip()]
            if len(codigo.strip()) < 10 or len(segmentos) < 2:
                continue
            if len(ls) > 24 or max(len(l) for l in ls) > 80:
                avisos.append(f"O código do capítulo \"{cap.get('titulo', '')}\" ficou grande e foi deixado de fora.")
                continue
            titulo = str(cap.get("titulo") or f"Parte {len(capitulos) + 1}")[:40]
            conferir_segmentos(segmentos, codigo, linguagem, avisos, nome=titulo)
            capitulos.append({"titulo": titulo, "arquivo": str(cap.get("arquivo") or arquivo)[:40],
                              "codigo": codigo, "segmentos": segmentos})
        if len(capitulos) < 2 or not pub.get("titulo"):
            raise ValueError("o roteiro do vídeo longo veio incompleto; tente de novo")
        try:
            capa_linha = int(r.get("capaLinha") or 0) or None
        except (TypeError, ValueError):
            capa_linha = None
        roteiro = {
            "slug": slug_livre(r, pub), "formato": "longo", "linguagem": linguagem, "voz": voz,
            "tituloTela": str(r.get("tituloTela") or nome.upper())[:40], "marca": marca.upper(),
            "hashtagsCanal": list(fixas),
            "capa": str(r.get("capa") or r.get("tituloTela") or "")[:40], "capaLinha": capa_linha,
            "capitulos": capitulos, "publicacao": publicacao_codigo(pub, 15), "avisos": avisos[:8],
        }
        return salvar_e_seguir(roteiro, avisos[:8])
    return tratar


def texto_roteiro(r):
    """Narração em texto corrido, para revisar antes de gerar o vídeo."""
    if r.get("capitulos"):
        partes = []
        for c in r["capitulos"]:
            partes.append("## " + c.get("titulo", ""))
            partes += [s.get("texto", "") for s in c.get("segmentos", [])]
        return "\n".join(partes)
    return "\n".join(s.get("texto", "") for s in r.get("segmentos", []))


# ---------------------------------------------------------------- dados
def ler_json(caminho, padrao):
    try:
        return json.loads(caminho.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return padrao


def ler_publicacao(pasta):
    """Separa o publicacao.txt nos blocos que a pessoa copia para o YouTube Studio."""
    arq = pasta / "publicacao.txt"
    if not arq.exists():
        return None
    t = arq.read_text(encoding="utf-8")

    def entre(inicio, fim):
        m = re.search(inicio + r"\n(.*?)(?:\n" + fim + r")", t, re.S)
        return m.group(1).strip() if m else ""

    duracao = (re.search(r"DURAÇÃO: (\S+)", t) or [None, ""])[1]
    if re.fullmatch(r"\d+(\.\d+)?", duracao):  # arquivos antigos: segundos ("36.9")
        s = round(float(duracao))
        duracao = f"{s // 60:02d}:{s % 60:02d}"
    return {
        "titulo": entre(r"^TÍTULO", r"\n"),
        "descricao": entre(r"=+ DESCRIÇÃO[^\n]*", r"={10,}"),
        "hashtags": entre(r"HASHTAGS COM #", r"\n"),
        "tags": entre(r"HASHTAGS SEM #[^\n]*", r"\n"),
        "tiktok": entre(r"=+ PARA O TIKTOK[^\n]*", r"={10,}"),
        "duracao": duracao,
        "completo": t,
    }


def listar_videos():
    publicados = ler_json(PUBLICADOS, {})
    videos = []
    if SAIDA.exists():
        for pasta in sorted(SAIDA.iterdir(), key=lambda p: p.stat().st_mtime, reverse=True):
            if not pasta.is_dir() or not (pasta / "video.mp4").exists():
                continue
            roteiro = ler_json(ROTEIROS / f"{pasta.name}.json", {}) or ler_json(pasta / "info.json", {})
            pub = ler_publicacao(pasta) or {}
            videos.append({
                "pasta": pasta.name,
                "formato": roteiro.get("formato", "short"),
                "dublagem": roteiro.get("origem") == "dublagem",
                "titulo": pub.get("titulo") or pasta.name,
                "duracao": pub.get("duracao", ""),
                "thumbnail": (pasta / "thumbnail.png").exists(),
                "gerado": datetime.fromtimestamp((pasta / "video.mp4").stat().st_mtime).strftime("%d/%m %H:%M"),
                "publicado": publicados.get(pasta.name),
            })
    return videos


def listar_roteiros():
    lista = []
    for arq in sorted(ROTEIROS.glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True):
        r = ler_json(arq, {})
        lista.append({
            "slug": arq.stem,
            "titulo": r.get("publicacao", {}).get("titulo", arq.stem),
            "formato": r.get("formato", "short"),
            "duracao": r.get("duracao", ""),
            "derivado": bool(r.get("origem")),
            "temShorts": any("short" in c for c in r.get("capitulos", [])),
            "pronto": (SAIDA / arq.stem / "video.mp4").exists(),
        })
    return lista


CORTES = RAIZ / "trabalho" / "cortes"


def ler_cortes(slug=None):
    """Análise de cortes (a mais recente, ou a do slug) com o texto falado em cada trecho."""
    if slug:
        arq = CORTES / slug / "cortes.json"
    else:
        todos = sorted(CORTES.glob("*/cortes.json"), key=lambda p: p.stat().st_mtime, reverse=True) \
            if CORTES.exists() else []
        arq = todos[0] if todos else None
    if not arq or not arq.exists():
        return {}
    dados = ler_json(arq, {})
    frases = ler_json(arq.parent / "transcricao.json", [])
    for c in dados.get("cortes", []):
        c["texto"] = " ".join(f["texto"] for f in frases if f["fim"] > c["inicio"] + 0.2 and f["inicio"] < c["fim"] - 0.2)
    dados["outros"] = [p.parent.name for p in sorted(CORTES.glob("*/cortes.json"),
                                                     key=lambda p: p.stat().st_mtime, reverse=True)][:10]
    return dados


# ---------------------------------------------------------------- chaves (Pexels/Pixabay) pelo painel
ARQ_ENV = RAIZ / ".env"
NOMES_CHAVES = {"pexels": "PEXELS_API_KEY", "pixabay": "PIXABAY_API_KEY"}


def chave_valida(v):
    return bool(v) and "cole_sua" not in v and len(v) >= 20


def estado_chaves():
    env = ler_env()
    return {k: chave_valida(env.get(nome, "")) for k, nome in NOMES_CHAVES.items()}


def testar_chave(qual, chave):
    """Confere a chave fazendo uma busca pequena. Devolve None se funcionou, ou o motivo."""
    import requests
    try:
        if qual == "pexels":
            r = requests.get("https://api.pexels.com/videos/search", params={"query": "cat", "per_page": 1},
                             headers={"Authorization": chave}, timeout=30)
        else:
            r = requests.get("https://pixabay.com/api/videos/", params={"key": chave, "q": "cat", "per_page": 3},
                             timeout=30)
    except requests.RequestException:
        return "não consegui falar com o site agora; confira a internet e tente de novo"
    if r.status_code in (400, 401, 403):
        return "essa chave não funcionou; copie de novo (sem espaços no começo ou no fim)"
    if r.status_code >= 400:
        return f"o site respondeu com erro ({r.status_code}); tente de novo em alguns minutos"
    return None


def salvar_chave(nome, valor):
    """Grava NOME=valor no .env (cria a partir do .env.exemplo se não existir), sem mexer no resto."""
    if not ARQ_ENV.exists():
        exemplo = RAIZ / ".env.exemplo"
        ARQ_ENV.write_text(exemplo.read_text(encoding="utf-8") if exemplo.exists() else "", encoding="utf-8")
    linhas = ARQ_ENV.read_text(encoding="utf-8").splitlines()
    for i, l in enumerate(linhas):
        if l.split("=", 1)[0].strip() == nome and not l.strip().startswith("#"):
            linhas[i] = f"{nome}={valor}"
            break
    else:
        linhas.append(f"{nome}={valor}")
    ARQ_ENV.write_text("\n".join(linhas) + "\n", encoding="utf-8")


def listar_radar():
    return sorted((p.stem for p in RADAR.glob("*.md")), reverse=True) if RADAR.exists() else []


# ---------------------------------------------------------------- servidor
class Painel(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def responder(self, dados, codigo=200, tipo="application/json; charset=utf-8"):
        corpo = dados if isinstance(dados, bytes) else json.dumps(dados, ensure_ascii=False).encode("utf-8")
        self.send_response(codigo)
        self.send_header("Content-Type", tipo)
        self.send_header("Content-Length", str(len(corpo)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(corpo)

    def erro(self, msg, codigo=400):
        self.responder({"erro": msg}, codigo)

    def corpo_json(self):
        n = int(self.headers.get("Content-Length") or 0)
        try:
            return json.loads(self.rfile.read(n) or b"{}")
        except ValueError:
            return {}

    def enviar_arquivo(self, arq):
        """Envia arquivo com suporte a Range (para o vídeo poder avançar/voltar)."""
        tamanho = arq.stat().st_size
        tipo = mimetypes.guess_type(arq.name)[0] or "application/octet-stream"
        ini, fim = 0, tamanho - 1
        m = re.match(r"bytes=(\d*)-(\d*)", self.headers.get("Range", ""))
        parcial = bool(m)
        if m:
            if m.group(1):
                ini = int(m.group(1))
                fim = int(m.group(2)) if m.group(2) else fim
            elif m.group(2):
                ini = max(0, tamanho - int(m.group(2)))
            fim = min(fim, tamanho - 1)
            if ini > fim:
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{tamanho}")
                self.end_headers()
                return
        self.send_response(206 if parcial else 200)
        self.send_header("Content-Type", tipo)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(fim - ini + 1))
        if parcial:
            self.send_header("Content-Range", f"bytes {ini}-{fim}/{tamanho}")
        self.end_headers()
        try:
            with open(arq, "rb") as f:
                f.seek(ini)
                falta = fim - ini + 1
                while falta > 0:
                    bloco = f.read(min(1024 * 512, falta))
                    if not bloco:
                        break
                    self.wfile.write(bloco)
                    falta -= len(bloco)
        except (ConnectionResetError, BrokenPipeError, ConnectionAbortedError):
            pass

    def do_GET(self):
        caminho = unquote(urlparse(self.path).path)
        partes = [p for p in caminho.split("/") if p]

        if caminho == "/":
            return self.responder(PAGINA.read_bytes(), tipo="text/html; charset=utf-8")
        if caminho == "/api/estado":
            return self.responder({
                "videos": listar_videos(), "roteiros": listar_roteiros(),
                "radar": listar_radar(), "tarefa": TAREFA.estado(), "claude": bool(achar_claude()),
                "canal": canal_cfg.carregar(obrigatorio=False), "categorias": canal_cfg.CATEGORIAS,
                "idiomas": {k: v["nome"] for k, v in canal_cfg.IDIOMAS.items()},
                "lembreteMedir": lembrete_medir(),
                "titulosGuardados": len(titulos_canal.ler()),
                "vozes": vozes_do_canal()[0],
                "chaves": estado_chaves(),
                "medicoes": sorted((p.stem for p in (RAIZ / "dados" / "medicoes").glob("*.md")), reverse=True),
            })
        if len(partes) == 3 and partes[:2] == ["api", "medicao"] and NOME_SEGURO.match(partes[2]):
            arq = RAIZ / "dados" / "medicoes" / f"{partes[2]}.md"
            if arq.exists():
                return self.responder({"md": arq.read_text(encoding="utf-8")})
            return self.erro("relatório não encontrado", 404)
        if caminho == "/api/atualizacao":
            return self.responder({**ATUALIZACAO, "inicioServidor": INICIO_SERVIDOR})
        if caminho == "/api/cortes":
            slug = parse_qs(urlparse(self.path).query).get("slug", [None])[0]
            if slug and not NOME_SEGURO.match(slug):
                return self.erro("análise não encontrada", 404)
            return self.responder(ler_cortes(slug))
        if len(partes) == 2 and partes[0] == "video-cortes" and NOME_SEGURO.match(partes[1]):
            arq = next((CORTES / partes[1]).glob("original.*"), None)
            if arq:
                return self.enviar_arquivo(arq)
            return self.erro("vídeo não encontrado", 404)
        if caminho == "/api/som-amostra":
            som = parse_qs(urlparse(self.path).query).get("som", [""])[0]
            arq = amostra_de_som(som)
            if not arq:
                return self.erro("não consegui gerar a amostra do som", 503)
            return self.enviar_arquivo(arq)
        if caminho == "/api/voz-amostra":
            voz = parse_qs(urlparse(self.path).query).get("voz", [""])[0]
            arq = amostra_de_voz(voz)
            if not arq:
                return self.erro("não consegui gerar a amostra agora; tente de novo", 503)
            return self.enviar_arquivo(arq)
        if caminho == "/api/tarefa":
            return self.responder(TAREFA.estado())
        if caminho == "/api/ideias":
            return self.responder(ler_json(IDEIAS, {}))
        if len(partes) == 3 and partes[:2] == ["api", "roteiro"] and NOME_SEGURO.match(partes[2]):
            r = ler_json(ROTEIROS / f"{partes[2]}.json", None)
            if r is None:
                return self.erro("roteiro não encontrado", 404)
            return self.responder({"slug": partes[2], "titulo": r.get("publicacao", {}).get("titulo", ""),
                                   "formato": r.get("formato"), "duracao": r.get("duracao"),
                                   "texto": texto_roteiro(r),
                                   "fontes": r.get("publicacao", {}).get("fontes", [])})
        if len(partes) == 3 and partes[:2] == ["api", "publicacao"] and NOME_SEGURO.match(partes[2]):
            pasta = SAIDA / partes[2]
            pub = ler_publicacao(pasta)
            if not pub:
                return self.erro("sem publicacao.txt", 404)
            pub["traducoes"] = ler_json(pasta / "traducoes.json", {})
            pub["legendas"] = sorted(p.name for p in pasta.glob("legenda.*.srt"))
            pub["temNarracao"] = (RAIZ / "public" / "projetos" / partes[2] / "props.json").exists() and \
                bool(ler_json(RAIZ / "public" / "projetos" / partes[2] / "props.json", {}).get("palavras"))
            return self.responder(pub)
        if len(partes) == 3 and partes[:2] == ["api", "radar"] and NOME_SEGURO.match(partes[2]):
            arq = RADAR / f"{partes[2]}.md"
            if arq.exists():
                dados_radar = ler_json(arq.with_suffix(".json"), {})
                return self.responder({"md": arq.read_text(encoding="utf-8"),
                                       "ranking": dados_radar.get("ranking", [])[:12]})
            return self.erro("relatório não encontrado", 404)
        if len(partes) == 3 and partes[0] == "arquivo" and all(NOME_SEGURO.match(p) for p in partes[1:]):
            arq = SAIDA / partes[1] / partes[2]
            if arq.is_file():
                return self.enviar_arquivo(arq)
        self.erro("não encontrado", 404)

    def receber_medicao(self, query):
        """Recebe a exportação do YouTube Studio (.zip ou .csv) e roda a análise."""
        if TAREFA.rodando:
            return self.erro("já tem uma tarefa rodando; espere terminar", 409)
        ext = Path(query.get("nome", ["x.zip"])[0]).suffix.lower()
        if ext not in (".zip", ".csv"):
            return self.erro("envie o arquivo .zip (ou .csv) exportado do YouTube Studio")
        tamanho = int(self.headers.get("Content-Length") or 0)
        if not 0 < tamanho <= 50 * 1024 * 1024:
            return self.erro("arquivo vazio ou grande demais (máximo 50 MB)")
        pasta = RAIZ / "dados" / "medicoes"
        pasta.mkdir(parents=True, exist_ok=True)
        destino = pasta / f"exportacao-{datetime.now():%Y%m%d-%H%M%S}{ext}"
        destino.write_bytes(self.rfile.read(tamanho))
        ok = TAREFA.iniciar("medir", "resultados", [sys.executable, "-I", "-u", "pipeline/medir.py", str(destino)])
        return self.responder({"ok": ok}) if ok else self.erro("já tem uma tarefa rodando", 409)

    def receber_video(self, query):
        """Recebe o vídeo enviado pela página (corpo = o próprio arquivo) e devolve o slug."""
        if TAREFA.rodando:
            return self.erro("já tem uma tarefa rodando; espere terminar", 409)
        ext = (query.get("ext", [".mp4"])[0] or ".mp4").lower()
        if ext not in EXTENSOES_VIDEO:
            return self.erro("formato de vídeo não aceito (use mp4, mov, webm, mkv, avi ou m4v)")
        tamanho = int(self.headers.get("Content-Length") or 0)
        if not 0 < tamanho <= LIMITE_ENVIO:
            return self.erro("o vídeo precisa ter até 4 GB")
        base = slugificar(query.get("titulo", [""])[0]) or "meu-video"
        slug = f"{base[:40]}-{datetime.now():%Y%m%d-%H%M%S}"
        pasta = RAIZ / "public" / "projetos" / slug
        pasta.mkdir(parents=True, exist_ok=True)
        destino = pasta / f"original{ext}"
        falta = tamanho
        try:
            with open(destino, "wb") as f:
                while falta > 0:
                    bloco = self.rfile.read(min(1024 * 1024, falta))
                    if not bloco:
                        break
                    f.write(bloco)
                    falta -= len(bloco)
        except (ConnectionResetError, ConnectionAbortedError):
            falta = 1
        if falta > 0:
            shutil.rmtree(pasta, ignore_errors=True)
            return self.erro("o envio foi interrompido; tente de novo")
        return self.responder({"slug": slug})

    def do_POST(self):
        if self.headers.get("Origin") not in (None, f"http://localhost:{PORTA}", f"http://127.0.0.1:{PORTA}"):
            return self.erro("origem não permitida", 403)
        url = urlparse(self.path)
        caminho = url.path
        py = [sys.executable, "-I", "-u"]

        if caminho == "/api/enviar-video":
            return self.receber_video(parse_qs(url.query))
        if caminho == "/api/medicao":
            return self.receber_medicao(parse_qs(url.query))

        dados = self.corpo_json()

        if caminho == "/api/dublar":
            slug = str(dados.get("slug", ""))
            pasta = RAIZ / "public" / "projetos" / slug
            if not NOME_SEGURO.match(slug) or not any(pasta.glob("original.*")):
                return self.erro("envie o vídeo primeiro", 400)
            texto = str(dados.get("texto", "")).strip()
            if not texto:
                return self.erro("cole o roteiro da narração", 400)
            cfg = {
                "texto": texto[:20000],
                "titulo": str(dados.get("titulo", "")).strip()[:100],
                "descricao": str(dados.get("descricao", "")).strip()[:4000],
                "somOriginal": dados.get("somOriginal") if dados.get("somOriginal") in ("sem", "baixo", "normal") else "baixo",
                "legendas": bool(dados.get("legendas", True)),
                "musica": bool(dados.get("musica", False)),
                "ate": "narracao" if dados.get("ate") == "narracao" else "video",
            }
            (pasta / "dublagem.json").write_text(json.dumps(cfg, ensure_ascii=False, indent=1), encoding="utf-8")
            ok = TAREFA.iniciar("dublar", slug, py + ["pipeline/dublar.py", slug])
            return self.responder({"ok": ok}) if ok else self.erro("já tem uma tarefa rodando", 409)

        if caminho == "/api/traduzir":
            pasta = str(dados.get("pasta", ""))
            if not NOME_SEGURO.match(pasta) or not (SAIDA / pasta / "video.mp4").exists():
                return self.erro("vídeo não encontrado", 404)
            ok = TAREFA.iniciar("traduzir", pasta, py + ["pipeline/traduzir.py", pasta])
            return self.responder({"ok": ok}) if ok else self.erro("já tem uma tarefa rodando", 409)

        if caminho == "/api/atualizar":
            if not ATUALIZACAO["git"]:
                return self.erro("este app não foi baixado com git; baixe de novo pelo GitHub")
            if ATUALIZACAO["alterados"]:
                return self.erro("você mudou arquivos do app; peça ao Claude Code para atualizar "
                                 "mantendo suas mudanças (git pull)")
            ok = TAREFA.iniciar("atualizar", "app", py + ["pipeline/atualizar.py"])
            return self.responder({"ok": ok}) if ok else self.erro("já tem uma tarefa rodando; espere terminar", 409)

        if caminho == "/api/radar":
            ok = TAREFA.iniciar("radar", "radar", py + ["pipeline/radar.py"])
            return self.responder({"ok": ok}) if ok else self.erro("já tem uma tarefa rodando", 409)

        if caminho == "/api/gerar":
            slug = str(dados.get("slug", ""))
            if not NOME_SEGURO.match(slug) or not (ROTEIROS / f"{slug}.json").exists():
                return self.erro("roteiro não encontrado", 404)
            cmd = py + ["pipeline/gerar_video.py", f"roteiros/{slug}.json"]
            if dados.get("semShorts"):
                cmd.append("--sem-shorts")
            if dados.get("soPublicacao"):
                cmd.append("--so-publicacao")
            total = 1
            roteiro = ler_json(ROTEIROS / f"{slug}.json", {})
            if roteiro.get("formato") == "longo" and not dados.get("semShorts") and not dados.get("soPublicacao"):
                total += sum("short" in c for c in roteiro.get("capitulos", []))
            ok = TAREFA.iniciar("gerar", slug, cmd, total_videos=total)
            return self.responder({"ok": ok}) if ok else self.erro("já tem uma tarefa rodando", 409)

        if caminho == "/api/configurar":
            nome = str(dados.get("nome", "")).strip()[:80]
            categoria = str(dados.get("categoria", "")).strip()[:80]
            if not nome or not categoria:
                return self.erro("informe o nome do canal e a categoria")
            atual = canal_cfg.carregar(obrigatorio=False) or {}
            lingua = dados.get("idioma") if dados.get("idioma") in canal_cfg.IDIOMAS else canal_cfg.IDIOMA_PADRAO
            cfg = canal_cfg.montar(nome, categoria, str(dados.get("descricao", ""))[:200], lingua)
            youtube = str(dados.get("youtube", "")).strip()[:200]
            if youtube:
                cfg["youtube"] = youtube
                SINCRONIA.clear()  # link novo: sincroniza os títulos na próxima volta
                threading.Thread(target=lambda: SINCRONIA.update(
                    zip(("novos", "total"), titulos_canal.sincronizar(youtube)), dia=datetime.now().strftime("%Y-%m-%d")),
                    daemon=True).start()
            elif atual.get("youtube"):
                cfg["youtube"] = atual["youtube"]
            if atual.get("categoria") == categoria and atual.get("idioma", canal_cfg.IDIOMA_PADRAO) == lingua:
                # mesma categoria e língua: mantém o radar, os horários e as voz/hashtags já ajustados
                manter = ["radar", "horarios", "voz", "hashtagsFim"]
                if atual.get("nome") == nome:  # mesmo nome: mantém também as chamadas personalizadas
                    manter += ["chamada", "chamadaFinal", "pergunta", "avisoIA", "hashtagsInicio"]
                for chave in manter:
                    if chave in atual:
                        cfg[chave] = atual[chave]
            canal_cfg.salvar(cfg)
            arquivo = cfg["radar"]["temas"]
            criar = not (RAIZ / arquivo).exists() and achar_claude() is not None and not TAREFA.rodando
            if criar:
                (RAIZ / arquivo).parent.mkdir(parents=True, exist_ok=True)
                cmd = comando_claude(["Read", "Glob", f"Write({arquivo})"])
                prompt = PROMPT_TEMAS.format(canal=descricao_canal(), arquivo=arquivo, lingua=lingua_canal(),
                                             wiki=canal_cfg.idioma(cfg)["wiki"])
                TAREFA.iniciar("temas", categoria, cmd, entrada=prompt, ao_terminar=ao_terminar_temas(arquivo))
            return self.responder({"ok": True, "criandoTemas": criar})

        if caminho == "/api/ideias":
            pedido = str(dados.get("pedido", "")).strip()[:600]
            formato = {"short": "Short (vertical)", "longo": "vídeo longo horizontal + Shorts",
                       "so-longo": "vídeo longo horizontal (sem Shorts)"}.get(
                dados.get("formato"), "escolha o melhor (Short ou vídeo longo)")
            if not pedido:
                return self.erro("escreva sobre o que é o vídeo")
            cmd = comando_claude(["Read", "Glob", "Grep"])
            if not cmd:
                return self.erro("não achei o Claude Code neste computador", 500)
            sinais = str(dados.get("sinais", "")).strip()[:600]
            prompt = PROMPT_IDEIAS.format(canal=descricao_canal(), aprendizados=APRENDIZADOS, lingua=lingua_canal(), pedido=pedido, formato=formato,
                                          sinais=f"Sinais do radar: {sinais}\n" if sinais else "")
            ok = TAREFA.iniciar("ideias", pedido, cmd, entrada=prompt,
                                ao_terminar=ao_terminar_ideias(pedido, dados.get("formato")))
            return self.responder({"ok": ok}) if ok else self.erro("já tem uma tarefa rodando", 409)

        if caminho == "/api/escrever":
            angulo = dados.get("angulo")
            if not isinstance(angulo, dict) or not angulo.get("titulo"):
                return self.erro("escolha um ângulo")
            cmd = comando_claude(["Read", "Glob", "Grep", "WebSearch", "WebFetch",
                                  "Write(roteiros/**)", "Edit(roteiros/**)"])
            if not cmd:
                return self.erro("não achei o Claude Code neste computador", 500)
            longo = angulo.get("formato") == "longo"
            sem_shorts = longo and bool(dados.get("semShorts"))
            modelo = ("exemplos/longo-exemplo.json (vídeo longo com capítulos; NÃO inclua os blocos \"short\": "
                      "a pessoa quer só o vídeo longo)" if sem_shorts else
                      "exemplos/longo-exemplo.json (vídeo longo com capítulos e blocos short)"
                      if longo else "exemplos/short-exemplo.json (Short)")
            obs = str(dados.get("obs", "")).strip()[:600]
            prompt = PROMPT_ROTEIRO.format(
                canal=descricao_canal(), modelo=modelo, lingua=lingua_canal(), animacoes=ANIMACOES_MANIM,
                angulo=json.dumps({k: angulo.get(k) for k in ("titulo", "formato", "duracao", "gancho", "resumo", "assuntos")},
                                  ensure_ascii=False, indent=1),
                obs=f"Observações do usuário: {obs}\n" if obs else "")
            ok = TAREFA.iniciar("roteiro", angulo["titulo"], cmd, entrada=prompt,
                                ao_terminar=ao_terminar_roteiro(sem_shorts))
            return self.responder({"ok": ok}) if ok else self.erro("já tem uma tarefa rodando", 409)

        if caminho == "/api/chaves":
            salvas = []
            for qual, nome in NOMES_CHAVES.items():
                valor = re.sub(r"\s+", "", str(dados.get(qual) or ""))
                if not valor:
                    continue
                if not re.fullmatch(r"[A-Za-z0-9_-]{10,120}", valor):
                    return self.erro(f"a chave do {qual.capitalize()} parece incompleta; copie de novo")
                motivo = testar_chave(qual, valor)
                if motivo:
                    return self.erro(f"{qual.capitalize()}: {motivo}")
                salvar_chave(nome, valor)
                salvas.append(qual)
            if not salvas:
                return self.erro("cole a chave antes de salvar")
            return self.responder({"ok": True, "salvas": salvas, "chaves": estado_chaves()})

        if caminho == "/api/cortes/analisar":
            slug = str(dados.get("slug", ""))
            if not NOME_SEGURO.match(slug) or not (
                    any((RAIZ / "public" / "projetos" / slug).glob("original.*")) or any((CORTES / slug).glob("original.*"))):
                return self.erro("envie o vídeo primeiro", 400)
            if not achar_claude():
                return self.erro("não achei o Claude Code neste computador", 500)
            ok = TAREFA.iniciar("cortes", slug, py + ["pipeline/cortes.py", "analisar", slug])
            return self.responder({"ok": ok}) if ok else self.erro("já tem uma tarefa rodando", 409)

        if caminho == "/api/cortes/montar":
            slug = str(dados.get("slug", ""))
            if not NOME_SEGURO.match(slug) or not (CORTES / slug / "cortes.json").exists():
                return self.erro("análise não encontrada", 404)
            escolhidos = []
            for c in dados.get("cortes") or []:
                try:
                    ini, fim = float(c["inicio"]), float(c["fim"])
                except (KeyError, TypeError, ValueError):
                    continue
                if 3 <= fim - ini <= 180:
                    escolhidos.append({"id": int(c.get("id") or len(escolhidos) + 1), "inicio": ini, "fim": fim,
                                       "tela": str(c.get("tela", ""))[:60], "titulo": str(c.get("titulo", ""))[:100]})
            if not escolhidos:
                return self.erro("marque pelo menos um trecho (de 3 s a 3 min)")
            (CORTES / slug / "montar.json").write_text(json.dumps(
                {"cortes": escolhidos, "legendas": bool(dados.get("legendas", True))}, ensure_ascii=False), encoding="utf-8")
            ok = TAREFA.iniciar("cortar", slug, py + ["pipeline/cortes.py", "montar", slug], total_videos=len(escolhidos))
            return self.responder({"ok": ok}) if ok else self.erro("já tem uma tarefa rodando", 409)

        if caminho == "/api/codigo-ideias":
            linguagem = dados.get("linguagem") if dados.get("linguagem") in LINGUAGENS else "outra"
            marca = str(dados.get("marca", "")).strip()[:40]
            pedido = str(dados.get("pedido", "")).strip()[:300]
            cmd = comando_claude(["Read"])
            if not cmd:
                return self.erro("não achei o Claude Code neste computador", 500)
            feitos = codigos_feitos()
            prompt = PROMPT_CODIGO_IDEIAS.format(
                linguagem=LINGUAGENS[linguagem][0] or "uma linguagem popular para iniciantes",
                canal=f'o canal "{marca}"' if marca else "um canal do YouTube",
                pedido=f"A pessoa pediu: {pedido}\n" if pedido else "",
                feitos="; ".join(feitos[-60:]) if feitos else "nenhum ainda")
            ok = TAREFA.iniciar("codigoideias", LINGUAGENS[linguagem][0] or "programação", cmd, entrada=prompt,
                                ao_terminar=ao_terminar_codigo_ideias(linguagem))
            return self.responder({"ok": ok}) if ok else self.erro("já tem uma tarefa rodando", 409)

        if caminho == "/api/codigo":
            so_assunto = dados.get("modo") == "assunto"  # o Claude escreve o código
            codigo = str(dados.get("codigo", "")).replace("\r\n", "\n").replace("\t", "    ").strip("\n")
            linhas = codigo.split("\n")
            if not so_assunto:
                if len(codigo.strip()) < 10:
                    return self.erro("cole o código (pelo menos uma linha), ou escolha \"Só o assunto\"")
                if len(linhas) > 25:
                    return self.erro("para um Short, use até 25 linhas de código (só o trecho que interessa)")
                if max(len(l) for l in linhas) > 80:
                    return self.erro("uma linha passou de 80 caracteres; quebre a linha para caber na tela do celular")
            conceito = str(dados.get("conceito", "")).strip()[:300]
            if not conceito:
                return self.erro("diga o que você quer ensinar" if not so_assunto else "diga sobre o que é o vídeo")
            linguagem = dados.get("linguagem") if dados.get("linguagem") in LINGUAGENS else "outra"
            vozes = vozes_do_canal()[0]
            voz = dados.get("voz") if dados.get("voz") in {v["id"] for v in vozes} else vozes[0]["id"]
            marca = str(dados.get("marca", "")).strip()[:40]  # vazio: o vídeo sai sem nome no topo
            # hashtags fixas do canal de programação (o canal.json é do canal principal)
            fixas = [h for h in re.split(r"[\s,;]+", str(dados.get("hashtags", "")).replace("#", " ")) if h][:3]
            cmd = comando_claude(["Read"])
            if not cmd:
                return self.erro("não achei o Claude Code neste computador", 500)
            nome_ling = LINGUAGENS[linguagem][0] or "uma linguagem popular para iniciantes"
            canal_txt = f'o canal "{marca}"' if marca else "um canal do YouTube"
            if dados.get("formato") == "longo":  # vídeo longo: o Claude escreve um código por capítulo
                referencia = ""
                if not so_assunto and codigo.strip():
                    referencia = ("A pessoa mandou este código como referência (use como base de um capítulo, "
                                  f"sem mudar o que ele faz):\n====\n{codigo}\n====\n")
                prompt = PROMPT_CODIGO_LONGO.format(canal=canal_txt, conceito=conceito, linguagem=nome_ling,
                                                    referencia=referencia)
                ok = TAREFA.iniciar("codigotextos", conceito[:60], cmd, entrada=prompt,
                                    ao_terminar=ao_terminar_codigo_longo(linguagem, voz, marca, fixas))
                return self.responder({"ok": ok}) if ok else self.erro("já tem uma tarefa rodando", 409)
            if so_assunto:
                bloco, regra, campo = BLOCO_CODIGO_CLAUDE.format(linguagem=nome_ling), REGRA_CODIGO_CLAUDE, ' "codigo": "...",'
            else:
                numerado = "\n".join(f"{i + 1:>2} | {l}" for i, l in enumerate(linhas))
                bloco = BLOCO_CODIGO_PESSOA.format(linguagem=nome_ling, numerado=numerado)
                regra, campo = REGRA_CODIGO_PESSOA, ""
            prompt = PROMPT_CODIGO.format(canal=f'o canal "{marca}"' if marca else "um canal do YouTube",
                                          bloco_codigo=bloco, regra_codigo=regra, campo_codigo=campo, conceito=conceito)
            ok = TAREFA.iniciar("codigotextos", conceito[:60], cmd, entrada=prompt,
                                ao_terminar=ao_terminar_codigo(None if so_assunto else codigo, linguagem, voz, marca, fixas))
            return self.responder({"ok": ok}) if ok else self.erro("já tem uma tarefa rodando", 409)

        if caminho == "/api/relax":
            lista_sons = [s for s in (dados.get("sons") or []) if s in SONS_RELAX]
            lista_sons = list(dict.fromkeys(lista_sons))  # vazia: o Claude escolhe
            try:
                minutos = int(dados.get("minutos", 60))
            except (TypeError, ValueError):
                minutos = 60
            if minutos not in DURACOES_RELAX:
                return self.erro("duração inválida")
            cmd = comando_claude(["Read", "WebSearch"])
            if not cmd:
                return self.erro("não achei o Claude Code neste computador", 500)
            prompt, duracao = prompt_relax(lista_sons, minutos, str(dados.get("ideia", "")))
            ok = TAREFA.iniciar("relaxtextos", duracao, cmd, entrada=prompt,
                                ao_terminar=ao_terminar_relax(lista_sons, minutos))
            return self.responder({"ok": ok}) if ok else self.erro("já tem uma tarefa rodando", 409)

        if caminho == "/api/roteiro-pronto":
            texto = str(dados.get("texto", "")).strip()
            if len(texto.split()) < 15:
                return self.erro("cole o roteiro inteiro (pelo menos algumas frases)")
            formato = "longo" if dados.get("formato") == "longo" else "short"
            vozes = vozes_do_canal()[0]
            voz = dados.get("voz") if dados.get("voz") in {v["id"] for v in vozes} else vozes[0]["id"]
            cmd = comando_claude(["Read", "Glob", "Grep", "Write(roteiros/**)", "Edit(roteiros/**)"])
            if not cmd:
                return self.erro("não achei o Claude Code neste computador", 500)
            longo = formato == "longo"
            prompt = PROMPT_PRONTO.format(
                canal=descricao_canal(), texto=texto[:30000], voz=voz, formato_json=formato,
                animacoes=ANIMACOES_MANIM if dados.get("animacoes", True) else SEM_ANIMACOES,
                formato=("vídeo longo horizontal (16:9)" if longo else "Short vertical (9:16)"),
                modelo=("exemplos/longo-exemplo.json (vídeo longo com capítulos)" if longo
                        else "exemplos/short-exemplo.json (Short)"),
                regra_formato=('Vídeo longo: organize em "capitulos". Se o texto tiver títulos de partes, '
                               "eles viram os títulos dos capítulos (e não são falados); senão, crie capítulos "
                               'curtos pelo assunto. NÃO crie blocos "short".' if longo else
                               'Short: tudo em "segmentos", sem capítulos.'))
            primeira = re.sub(r"\s+", " ", texto)[:60]
            ok = TAREFA.iniciar("pronto", primeira, cmd, entrada=prompt,
                                ao_terminar=ao_terminar_pronto(voz, formato, bool(dados.get("animacoes", True))))
            return self.responder({"ok": ok}) if ok else self.erro("já tem uma tarefa rodando", 409)

        if caminho == "/api/publicado":
            pasta = str(dados.get("pasta", ""))
            if not NOME_SEGURO.match(pasta):
                return self.erro("pasta inválida")
            pubs = ler_json(PUBLICADOS, {})
            if dados.get("publicado"):
                pubs[pasta] = datetime.now().strftime("%d/%m/%Y")
            else:
                pubs.pop(pasta, None)
            PUBLICADOS.write_text(json.dumps(pubs, ensure_ascii=False, indent=1), encoding="utf-8")
            return self.responder({"ok": True})

        if caminho == "/api/abrir-pasta":
            pasta = str(dados.get("pasta", ""))
            alvo = SAIDA / pasta if pasta and NOME_SEGURO.match(pasta) else SAIDA
            if alvo.is_dir() and hasattr(os, "startfile"):
                os.startfile(alvo)
                return self.responder({"ok": True})
            return self.erro("pasta não encontrada", 404)

        self.erro("não encontrado", 404)


def main():
    global PORTA
    for arg in sys.argv[1:]:
        if arg.startswith("--porta="):
            PORTA = int(arg.split("=", 1)[1])
    abrir = "--sem-navegador" not in sys.argv
    url = f"http://localhost:{PORTA}"
    # Se o painel já está aberto em outra janela, só abre o navegador.
    with socket.socket() as s:
        s.settimeout(0.5)
        if s.connect_ex(("127.0.0.1", PORTA)) == 0:
            print(f"O painel já está rodando em {url}")
            if abrir:
                webbrowser.open(url)
            return
    servidor = ThreadingHTTPServer(("127.0.0.1", PORTA), Painel)
    print(f"Painel aberto em {url}  (feche esta janela para desligar)", flush=True)
    threading.Thread(target=vigiar_atualizacoes, daemon=True).start()
    threading.Thread(target=radar_diario, daemon=True).start()
    if abrir:
        threading.Timer(0.8, webbrowser.open, args=(url,)).start()
    try:
        servidor.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
