"""Servidor HTTP: recebe o webhook do Chatwoot e entrega ao Atendente."""

import hashlib
import hmac
import logging
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

from fastapi import FastAPI, Request, Response

from . import config
from .assistente_ia import AssistenteIA
from .atendente import Atendente
from .cerebro import Cerebro, claude_instalado, token_configurado
from .chatwoot import Chatwoot
from .planos import Planos
from .vinculo import Vinculo

logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"), format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("atendente.main")

CFG = config.carregar()


def impressao_do_codigo(raiz: Path = Path(__file__).resolve().parent.parent) -> str:
    """Versao do que esta rodando: hash curto de app/*.py e conhecimento/*.
    O container nao tem o .git; o mesmo calculo feito no repositorio mostra se a versao e a esperada."""
    h = hashlib.sha256()
    conhecimento = [p for p in (raiz / "conhecimento").rglob("*") if p.is_file()]
    for arq in sorted(list((raiz / "app").glob("*.py")) + conhecimento):
        h.update(arq.relative_to(raiz).as_posix().encode())
        h.update(arq.read_bytes().replace(b"\r\n", b"\n"))
    return h.hexdigest()[:10]


VERSAO = impressao_do_codigo()
INICIADO_EM = datetime.now(timezone(timedelta(hours=-3))).strftime("%d/%m/%Y %H:%M")
app = FastAPI(title="Atendente EnsinoPlus")
_atendente: Atendente | None = None


def validacao_ligada() -> bool:
    return bool(CFG.gateway_url and CFG.vinculo_segredo)


def atendente() -> Atendente:
    global _atendente
    if _atendente is None:
        _atendente = Atendente(
            CFG,
            Chatwoot(CFG.chatwoot_url, CFG.chatwoot_account_id, CFG.chatwoot_api_token),
            Cerebro(CFG),
            Planos(CFG.planos_url),
            vinculo=Vinculo(CFG.gateway_url, CFG.vinculo_segredo) if validacao_ligada() else None,
        )
    return _atendente


def segredo_valido(segredo: str) -> bool:
    """Compara em tempo constante (o Chatwoot nao assina o corpo do webhook)."""
    return bool(CFG.webhook_segredo) and hmac.compare_digest(segredo.encode(), CFG.webhook_segredo.encode())


@app.get("/saude")
async def saude() -> dict:
    # Nunca mostra valores secretos. Os tamanhos ajudam a ver se um valor foi colado no lugar errado:
    # o segredo do webhook gerado tem 40 caracteres e e bem menor que os tokens.
    return {
        "ok": True,
        # versao: compare com `python -c "from app.main import VERSAO; print(VERSAO)"` no repositorio.
        "versao": VERSAO,
        "iniciado_em": INICIADO_EM + " (Brasilia)",
        "modo": CFG.modo,
        "caixas": sorted(CFG.inbox_ids),
        # Id (nao secreto) do agente que recebe as transferencias. null = a conversa nao e atribuida.
        "atendente_humano_id": CFG.atendente_humano_id,
        "mensagem_transferencia": CFG.mensagem_transferencia,
        "claude_instalado": claude_instalado(),
        "token_configurado": token_configurado(),
        "validacao_whatsapp": validacao_ligada(),
        "tamanhos": {
            "webhook_segredo": len(CFG.webhook_segredo),
            "chatwoot_token": len(CFG.chatwoot_api_token),
            "claude_token": len(os.getenv("CLAUDE_CODE_OAUTH_TOKEN", "").strip()),
        },
    }


@app.get("/diagnostico/{segredo}", response_model=None)
async def diagnostico(segredo: str):
    """Autoteste protegido pelo segredo do webhook: o token do Chatwoot e o login do Claude Code funcionam?"""
    if not segredo_valido(segredo):
        return Response(status_code=403)
    a = atendente()
    return {
        "chatwoot": await a.chatwoot.perfil(),
        "atendente_humano": await a.chatwoot.conferir_agente(CFG.atendente_humano_id, CFG.inbox_ids),
        "claude": await a.cerebro.testar(),
        # Consulta um numero qualquer: so confere se o gateway responde e aceita o segredo.
        "validacao_whatsapp": (
            {"ok": (await a.vinculo.consultar("5500000000000")) is not None} if a.vinculo else {"ok": False, "erro": "desligada"}
        ),
    }


_assistente_ia: AssistenteIA | None = None


def assistente_ia() -> AssistenteIA:
    global _assistente_ia
    if _assistente_ia is None:
        _assistente_ia = AssistenteIA(Planos(CFG.planos_url), openai_url=CFG.ia_destino_url)
    return _assistente_ia


@app.post("/ia/{segredo}/v1/{caminho:path}")
async def ia_do_chatwoot(segredo: str, caminho: str, request: Request) -> Response:
    """Botao ✨ do Chatwoot. No super admin: CAPTAIN_OPEN_AI_ENDPOINT = http://<este app>:8000/ia/<WEBHOOK_SEGREDO>"""
    if not segredo_valido(segredo):
        return Response(status_code=403)
    status, corpo, tipo = await assistente_ia().encaminhar(
        caminho, await request.body(), request.headers.get("authorization", "")
    )
    return Response(content=corpo, status_code=status, media_type=tipo)


@app.post("/webhooks/chatwoot/{segredo}")
async def webhook(segredo: str, request: Request) -> Response:
    if not segredo_valido(segredo):
        return Response(status_code=403)
    try:
        ev = await request.json()
        atendente().receber(ev)
    except Exception:
        log.exception("erro ao receber evento")
    return Response(status_code=200)
