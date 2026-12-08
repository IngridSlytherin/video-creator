"""
Guarda os SEUS dados (canal, regras, roteiros, histórico, músicas) num repositório PRIVADO seu no GitHub,
separado do app. Assim dá para trocar de computador sem perder nada.

Uso:
    python -I pipeline/meus_dados.py ligar https://github.com/SEU-USUARIO/SEU-REPO-PRIVADO.git
        (uma vez só, neste computador: liga a pasta do app ao seu repositório privado)
    python -I pipeline/meus_dados.py salvar
        (envia o que mudou; é o que o "Salvar meus dados.bat" faz)
    python -I pipeline/meus_dados.py restaurar https://github.com/SEU-USUARIO/SEU-REPO-PRIVADO.git
        (num computador novo, depois de instalar o app: traz os seus dados de volta)
    python -I pipeline/meus_dados.py chaves sim     (opcional: as chaves do .env também vão; só em repo PRIVADO)
    python -I pipeline/meus_dados.py chaves nao     (volta a deixar as chaves de fora)

Como funciona: um segundo git, guardado em .git-dados/, que só enxerga os arquivos da lista abaixo.
O git do app (.git/) continua cuidando só do app. NÃO vão para o repositório: os vídeos prontos (saida/,
pesados demais), o cache de buscas do Pixabay (refeito sozinho) e, a menos que você peça ("chaves sim"),
as chaves (.env).
"""
import subprocess
import sys
from datetime import datetime
from pathlib import Path

RAIZ = Path(__file__).resolve().parent.parent
GIT_DADOS = RAIZ / ".git-dados"

# O que é da pessoa (o resto fica de fora). Regras no formato do .gitignore: ignora tudo e libera a lista.
INCLUIR = """# Este arquivo é escrito por pipeline/meus_dados.py: o que vai para o repositório de dados.
/*
!/dados/
/dados/cache-pixabay/
!/roteiros/
!/codigo/
!/relax/
!/historico.json
!/public/
/public/*
!/public/musica/
"""


def git(*args, verificar=True, capturar=False):
    cmd = ["git", f"--git-dir={GIT_DADOS}", f"--work-tree={RAIZ}", *args]
    r = subprocess.run(cmd, cwd=RAIZ, text=True, encoding="utf-8", errors="replace",
                       capture_output=capturar)
    if verificar and r.returncode != 0:
        if capturar:
            print((r.stdout or "") + (r.stderr or ""))
        sys.exit(f"Erro no git: {' '.join(args[:2])}")
    return r


def preparar_regras():
    (GIT_DADOS / "info").mkdir(parents=True, exist_ok=True)
    (GIT_DADOS / "info" / "exclude").write_text(INCLUIR, encoding="utf-8")
    git("config", "status.showUntrackedFiles", "all")


def ligar(url):
    if GIT_DADOS.exists():
        sys.exit("Este computador já está ligado a um repositório de dados (.git-dados). Use: salvar")
    subprocess.run(["git", "init", "--quiet", f"--separate-git-dir={GIT_DADOS}", str(RAIZ / ".tmp-dados")], check=True)
    _limpar_tmp()
    git("config", "core.worktree", str(RAIZ))
    git("config", "core.bare", "false")
    preparar_regras()
    git("symbolic-ref", "HEAD", "refs/heads/main")
    git("remote", "add", "origin", url)
    print("Ligado. Agora rode: salvar")


def _limpar_tmp():
    tmp = RAIZ / ".tmp-dados"
    if tmp.exists():
        for f in tmp.iterdir():
            f.unlink()
        tmp.rmdir()


def salvar():
    if not GIT_DADOS.exists():
        sys.exit("Ainda não está ligado a um repositório. Rode primeiro: ligar <endereço do repositório privado>")
    preparar_regras()
    # --force: o .gitignore do app esconde justamente os dados pessoais (para não irem para o app público)
    git("add", "-A", "--force", "dados", "roteiros", "codigo", "relax",
        "historico.json", "public/musica", verificar=False, capturar=True)
    git("rm", "-r", "--cached", "--quiet", "--ignore-unmatch", "dados/cache-pixabay", verificar=False, capturar=True)
    if chaves_ligadas() and (RAIZ / ".env").exists():  # só se a pessoa pediu ("chaves sim")
        git("add", "--force", ".env", verificar=False, capturar=True)
    mudou = git("status", "--porcelain", capturar=True).stdout.strip()
    if not mudou:
        print("Nada mudou desde o último salvamento.")
    else:
        n = len(mudou.splitlines())
        git("commit", "--quiet", "-m", f"Dados de {datetime.now():%d/%m/%Y %H:%M} ({n} arquivo(s))")
        print(f"{n} arquivo(s) guardado(s).")
    print("Enviando para o GitHub...")
    r = git("push", "--quiet", "-u", "origin", "main", verificar=False, capturar=True)
    if r.returncode != 0:
        print((r.stderr or "").strip())
        sys.exit("Não consegui enviar. Confira a internet e se você está logada no GitHub neste computador.")
    print("Pronto! Seus dados estão no seu repositório privado.")


def restaurar(url):
    if GIT_DADOS.exists():
        sys.exit("Este computador já tem um repositório de dados (.git-dados). Para trazer o mais novo: "
                 "git --git-dir=.git-dados --work-tree=. pull")
    subprocess.run(["git", "clone", "--quiet", "--no-checkout", f"--separate-git-dir={GIT_DADOS}", url,
                    str(RAIZ / ".tmp-dados")], check=True)
    _limpar_tmp()
    git("config", "core.worktree", str(RAIZ))
    git("config", "core.bare", "false")
    preparar_regras()
    git("checkout", "--force", "main")
    tem_chaves = ".env" in git("ls-tree", "--name-only", "HEAD", capturar=True).stdout.split()
    if tem_chaves:  # o repositório já guardava as chaves: continua guardando neste computador
        git("config", "dados.incluirChaves", "true")
        print("Pronto! Seus dados e as suas chaves voltaram. É só abrir o painel.")
    else:
        print("Pronto! Seus dados voltaram. Coloque as chaves de novo em 🔑 Chaves, no painel.")


def chaves_ligadas():
    r = git("config", "--get", "dados.incluirChaves", verificar=False, capturar=True)
    return r.stdout.strip() == "true"


def chaves(opcao):
    """Liga ou desliga guardar as chaves (.env) junto com os dados. Desligado por padrão."""
    if not GIT_DADOS.exists():
        sys.exit("Ainda não está ligado a um repositório. Rode primeiro: ligar <endereço do repositório privado>")
    if opcao == "sim":
        git("config", "dados.incluirChaves", "true")
        print("As chaves (.env) vão junto nos próximos salvamentos. Só faça isso com repositório PRIVADO.")
    else:
        git("config", "dados.incluirChaves", "false")
        git("rm", "--cached", "--quiet", "--ignore-unmatch", ".env", verificar=False, capturar=True)
        print("As chaves deixam de ir nos próximos salvamentos. Elas continuam no histórico do repositório: "
              "se quiser, gere chaves novas no Pexels/Pixabay.")


if __name__ == "__main__":
    acao = sys.argv[1] if len(sys.argv) > 1 else ""
    if acao == "salvar":
        salvar()
    elif acao == "chaves" and len(sys.argv) == 3 and sys.argv[2] in ("sim", "nao", "não"):
        chaves(sys.argv[2])
    elif acao in ("ligar", "restaurar") and len(sys.argv) == 3:
        (ligar if acao == "ligar" else restaurar)(sys.argv[2])
    else:
        sys.exit(__doc__)
