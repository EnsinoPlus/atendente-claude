"""Intermediario do botao de IA (✨) do Chatwoot: junta as informacoes da Ensino Plus ao pedido.

O Chatwoot 4.16 manda os pedidos do ✨ para `<CAPTAIN_OPEN_AI_ENDPOINT>/v1/chat/completions`, no formato da
OpenAI, com a chave da integracao OpenAI no cabecalho Authorization. Com esse endereco apontando para ca
(`http://ensinoplus_atendente-claude:8000/ia/<WEBHOOK_SEGREDO>`), cada pedido passa por aqui:

- **Sugerir resposta** (e o "refinar" de uma sugestao): recebe, no fim do prompt de sistema, os fatos da
  empresa (secoes de `conhecimento/atendimento.md`) e os precos oficiais do momento.
- **Demais funcoes** (melhorar texto, corrigir ortografia, trocar o tom, resumir, etiquetas): passam sem mudanca,
  para a IA nao enfiar informacao de produto num texto que so devia ser reescrito.

O pedido segue para o destino (IA_DESTINO_URL, o 9router) com a mesma chave; a resposta volta ao Chatwoot
como veio. Nada da conversa e gravado
em log.
"""

import copy
import json
import logging

import httpx

from .cerebro import CONHECIMENTO

log = logging.getLogger("atendente.assistente_ia")

OPENAI_URL = "https://api.openai.com"

# Inicio do prompt de "sugerir resposta" (lib/integrations/openai/openai_prompts/reply.liquid, Chatwoot 4.16)
# e trecho do prompt de "refinar" quando a acao anterior foi uma sugestao (lib/captain/follow_up_service.rb).
MARCA_SUGESTAO = "You are helping a customer support agent draft their next reply"
MARCA_REFINAR_SUGESTAO = "reply suggestion action"

# Trecho da base com os fatos da empresa: de "## A empresa" ate antes de "## Validação do WhatsApp".
# O resto do arquivo sao instrucoes do robo (transferir, formato JSON) que nao servem ao ✨.
INICIO_FATOS = "## A empresa"
FIM_FATOS = "## Validação do WhatsApp"

# Caminhos aceitos depois de /v1/ (o Chatwoot so usa chat/completions).
CAMINHOS = ("chat/completions",)


def fatos_da_empresa(texto: str = CONHECIMENTO) -> str:
    inicio = texto.find(INICIO_FATOS)
    fim = texto.find(FIM_FATOS, inicio + 1)
    if inicio == -1 or fim == -1:
        raise ValueError("secoes de fatos nao encontradas em conhecimento/atendimento.md")
    return texto[inicio:fim].strip()


FATOS = fatos_da_empresa()


def instrucoes(fatos: str, planos: str | None) -> str:
    precos = planos or "(indisponível agora: NÃO cite valores; indique a página de planos que está nas informações acima)"
    return (
        "\n\n---\n"
        "Informações oficiais da Ensino Plus, a empresa deste atendimento. São fatos da empresa: use-os para "
        "escrever a resposta. Só afirme o que estiver escrito aqui; não invente preços, prazos, funcionalidades "
        "nem links. Se a resposta não estiver aqui, escreva uma resposta curta dizendo que vai confirmar a "
        "informação e retorna em seguida. Escreva em português do Brasil, a menos que o cliente use outro idioma. "
        "Em conversa de WhatsApp, nada de títulos nem tabelas; para destacar, use *negrito* com um asterisco de "
        "cada lado.\n\n"
        "<informacoes_ensinoplus>\n" + fatos + "\n</informacoes_ensinoplus>\n\n"
        "Preços atuais do Calc Machine Connect (lista oficial, consultada agora):\n" + precos
    )


def _texto(conteudo) -> str:
    if isinstance(conteudo, str):
        return conteudo
    if isinstance(conteudo, list):
        return "".join(p.get("text", "") for p in conteudo if isinstance(p, dict))
    return ""


def _mensagem_de_sistema(corpo: dict) -> dict | None:
    for m in corpo.get("messages") or []:
        if isinstance(m, dict) and m.get("role") in ("system", "developer"):
            return m
    return None


def pede_resposta_ao_cliente(corpo: dict) -> bool:
    """O pedido e uma sugestao de resposta (ou o refinamento de uma)?"""
    sistema = _mensagem_de_sistema(corpo)
    if sistema is None:
        return False
    texto = _texto(sistema.get("content"))
    return texto.startswith(MARCA_SUGESTAO) or MARCA_REFINAR_SUGESTAO in texto


def enriquecer(corpo: dict, fatos: str, planos: str | None) -> dict:
    """Copia do pedido com as informacoes da empresa no fim do prompt de sistema."""
    novo = copy.deepcopy(corpo)
    sistema = _mensagem_de_sistema(novo)
    extra = instrucoes(fatos, planos)
    if isinstance(sistema["content"], list):
        sistema["content"].append({"type": "text", "text": extra})
    else:
        sistema["content"] = _texto(sistema["content"]) + extra
    return novo


def instrucoes_como_system(corpo: dict) -> dict:
    """O Chatwoot (ruby_llm) manda as instrucoes com o papel "developer", e o 9router descarta esse papel ao
    repassar para o Claude: a IA respondia sem instrucao nenhuma. Com "system" o 9router as entrega."""
    msgs = corpo.get("messages")
    if not isinstance(msgs, list) or not any(isinstance(m, dict) and m.get("role") == "developer" for m in msgs):
        return corpo
    novo = dict(corpo)
    novo["messages"] = [
        {**m, "role": "system"} if isinstance(m, dict) and m.get("role") == "developer" else m for m in msgs
    ]
    return novo


class AssistenteIA:
    def __init__(self, planos, http: httpx.AsyncClient | None = None, openai_url: str = OPENAI_URL, fatos: str = FATOS):
        self.planos = planos
        self.http = http or httpx.AsyncClient(timeout=httpx.Timeout(90, connect=10))
        self.openai_url = openai_url.rstrip("/")
        self.fatos = fatos

    async def encaminhar(self, caminho: str, corpo_bruto: bytes, autorizacao: str) -> tuple[int, bytes, str]:
        """Devolve (status, corpo, content-type) da OpenAI."""
        if caminho not in CAMINHOS:
            return 404, b'{"error":{"message":"caminho nao suportado"}}', "application/json"
        try:
            corpo = json.loads(corpo_bruto or b"{}")
        except ValueError:
            return 400, b'{"error":{"message":"JSON invalido"}}', "application/json"
        if not isinstance(corpo, dict):
            return 400, b'{"error":{"message":"JSON invalido"}}', "application/json"

        if pede_resposta_ao_cliente(corpo):
            corpo = enriquecer(corpo, self.fatos, await self.planos.texto())
            log.info("✨ sugestao de resposta: informacoes da Ensino Plus incluidas (modelo %s)", corpo.get("model"))
        else:
            log.info("✨ pedido repassado so com o papel das instrucoes ajustado (modelo %s)", corpo.get("model"))
        corpo = instrucoes_como_system(corpo)

        try:
            resp = await self.http.post(
                f"{self.openai_url}/v1/{caminho}",
                content=json.dumps(corpo, ensure_ascii=False).encode("utf-8"),
                headers={"Authorization": autorizacao, "Content-Type": "application/json"},
            )
        except httpx.HTTPError as e:
            log.error("✨ falha ao falar com o destino da IA: %s", type(e).__name__)
            return 502, b'{"error":{"message":"falha ao falar com o destino da IA"}}', "application/json"
        if resp.status_code >= 400:
            log.warning("✨ destino da IA respondeu %s", resp.status_code)
        return resp.status_code, resp.content, resp.headers.get("content-type", "application/json")
