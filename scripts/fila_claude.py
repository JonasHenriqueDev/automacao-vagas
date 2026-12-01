"""Cliente da fila do Claude, usado pela rotina agendada na nuvem (só biblioteca padrão).

    python scripts/fila_claude.py baixar      # grava os pedidos pendentes em fila/<id>.json
    python scripts/fila_claude.py enviar      # envia cada fila/<id>.resposta.txt e mostra aceitas/recusadas
    python scripts/fila_claude.py processar   # pede a rodada sem coleta e espera terminar

Variáveis: FILA_TOKEN (obrigatória), FILA_URL (padrão https://vagasautomacao.duckdns.org),
FILA_MODELO (nome gravado no histórico, padrão "claude-rotina"). O token nunca é impresso.
"""
from __future__ import annotations

import json
import os
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

URL = os.environ.get("FILA_URL", "https://vagasautomacao.duckdns.org").rstrip("/")
PASTA = Path(os.environ.get("FILA_PASTA", "fila"))


def _pedir(metodo: str, caminho: str, corpo: dict | None = None) -> tuple[int, dict]:
    token = os.environ.get("FILA_TOKEN", "").strip()
    if not token:
        sys.exit("FILA_TOKEN não definido no ambiente.")
    dados = json.dumps(corpo).encode() if corpo is not None else None
    req = urllib.request.Request(f"{URL}{caminho}", data=dados, method=metodo, headers={
        "Authorization": f"Bearer {token}", "Content-Type": "application/json", "User-Agent": "fila-claude/1"})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return r.status, json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read() or b"{}")
        except json.JSONDecodeError:
            return e.code, {"detail": f"HTTP {e.code}"}


def baixar(limite: int = 10) -> None:
    status, d = _pedir("GET", f"/api/fila?limite={limite}")
    if status != 200:
        sys.exit(f"Falha ao buscar a fila: HTTP {status} {d.get('detail', '')}")
    PASTA.mkdir(exist_ok=True)
    for t in d["tarefas"]:
        (PASTA / f"{t['id']}.json").write_text(json.dumps(t, ensure_ascii=False, indent=1), encoding="utf-8")
    ids = [t["id"] for t in d["tarefas"]]
    print(f"{len(ids)} pedido(s) baixado(s) em {PASTA}/ (de {d['pendentes']} pendente(s)): {ids}")


def enviar() -> None:
    modelo = os.environ.get("FILA_MODELO", "claude-rotina")
    aceitas = recusadas = 0
    for arq in sorted(PASTA.glob("*.resposta.txt")):
        t_id = arq.name.split(".")[0]
        status, d = _pedir("POST", f"/api/fila/{t_id}", {"texto": arq.read_text(encoding="utf-8"), "modelo": modelo})
        if status == 200:
            aceitas += 1
            arq.rename(arq.with_suffix(".enviada"))
            print(f"#{t_id}: aceita")
        else:
            recusadas += 1
            print(f"#{t_id}: RECUSADA (HTTP {status}): {d.get('detail', '')}")
    print(f"Enviadas: {aceitas} aceita(s), {recusadas} recusada(s).")


def processar(espera_max_s: int = 900) -> None:
    status, d = _pedir("POST", "/api/fila/processar")
    if status == 409:
        print("Já havia uma execução em andamento; esperando ela terminar.")
    elif status != 200:
        sys.exit(f"Falha ao pedir o processamento: HTTP {status} {d.get('detail', '')}")
    inicio = time.monotonic()
    while time.monotonic() - inicio < espera_max_s:
        time.sleep(10)
        _, e = _pedir("GET", "/api/fila/estado")
        if not e.get("rodando"):
            print(f"Processamento concluído. Pedidos pendentes agora: {e.get('pendentes')}")
            return
    print("O processamento ainda está rodando; o que sobrar fica para a próxima vez.")


if __name__ == "__main__":
    comando = sys.argv[1] if len(sys.argv) > 1 else ""
    if comando == "baixar":
        baixar(int(sys.argv[2]) if len(sys.argv) > 2 else 10)
    elif comando == "enviar":
        enviar()
    elif comando == "processar":
        processar()
    else:
        sys.exit(__doc__)
