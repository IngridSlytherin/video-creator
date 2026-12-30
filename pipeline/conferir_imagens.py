"""Confere se o Pexels/Pixabay têm vídeos dos assuntos de um tema, com os MESMOS filtros do gerador.

O painel chama sozinho depois das ideias e do roteiro. Entrada (stdin) e saída em JSON:
    entrada: [{"nome": "galgo", "busca": ["greyhound running"], "termos": ["greyhound"], "evitar": []}, ...]
    saída:   [{"nome": "galgo", "clipes": 0}, ...]
"clipes": null quer dizer "não deu para conferir" (sem internet, chave errada...), que é diferente de 0.
"""
import json
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import gerar_video as gv

DURACAO_MINIMA = 3.0  # um corte de Short tem uns 2,5 s, mais a folga que o gerador pede
POUCOS = 5            # com menos que isso na 1ª página, olha também a 2ª (como o gerador faz)

falhas = []
gv.log = falhas.append  # as buscas avisam por aqui quando o site não responde (e o stdout fica só com o JSON)


def buscar(consulta, orientacao, paginas):
    """Devolve (vídeos, deu_certo)."""
    try:
        videos = gv.buscar_pexels(consulta, orientacao, paginas)
    except Exception:  # chave errada, limite de buscas...
        return [], False
    if paginas == 1:  # o Pixabay não tem páginas aqui: basta uma vez
        videos = videos + gv.buscar_pixabay(consulta, orientacao)
    return videos, True


def contar(assuntos):
    guardado = {}  # os ângulos costumam repetir buscas, e o Pexels limita a 200 por hora

    def rodada(lista, paginas):
        pedidos = {(b, o, paginas) for a in lista for b in a["busca"] for o in ("portrait", "landscape")}
        pedidos = [p for p in pedidos if p not in guardado]
        with ThreadPoolExecutor(4) as ex:
            guardado.update(zip(pedidos, ex.map(lambda p: buscar(*p), pedidos)))

    def clipes(a):
        ids, ok = set(), True
        for (busca, _, _), (videos, deu_certo) in guardado.items():
            if busca in a["busca"]:
                ok = ok and deu_certo
                ids |= {v["id"] for v in videos if v.get("url") not in gv.BLOQUEADOS
                        and gv.relevante(v, a["termos"], a.get("evitar") or [])
                        and v.get("duration", 0) >= DURACAO_MINIMA}
        return len(ids), ok

    rodada(assuntos, 1)
    rodada([a for a in assuntos if clipes(a)[0] < POUCOS], 2)
    saida = []
    for a in assuntos:
        n, ok = clipes(a)
        # zero só vale como zero se todas as buscas funcionaram
        saida.append({"nome": a["nome"], "clipes": None if n == 0 and (falhas or not ok) else n})
    return saida


if __name__ == "__main__":
    pedido = json.loads(sys.stdin.buffer.read().decode("utf-8"))
    sys.stdout.buffer.write(json.dumps(contar(pedido), ensure_ascii=False).encode("utf-8"))
