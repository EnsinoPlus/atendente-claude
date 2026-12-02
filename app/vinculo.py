"""Validacao do WhatsApp: liga o numero da conversa a uma conta da Suite.

Quem faz o trabalho e o gateway da Suite (gateway/whatsapp_vinculo.js no SUITE-INTEGRADO): envia o link ao e-mail,
e a pessoa confirma ENTRANDO com a conta. Aqui so pedimos o link e consultamos se o numero ja esta ligado.
O e-mail nunca e conferido aqui: a resposta do gateway e a mesma com ou sem conta.
"""

import logging
import re

import httpx

log = logging.getLogger("atendente.vinculo")

EMAIL_RE = re.compile(r"^[^\s@<>\"']{1,64}@[A-Za-z0-9.-]{1,190}\.[A-Za-z]{2,24}$")


def normalizar_email(valor: str) -> str | None:
    e = (valor or "").strip().lower()
    return e if len(e) <= 254 and EMAIL_RE.match(e) else None


def mascarar_email(email: str) -> str:
    nome, _, dominio = (email or "").partition("@")
    return f"{nome[:2]}***@{dominio}" if nome and dominio else ""


class Vinculo:
    def __init__(self, url: str, segredo: str, http: httpx.AsyncClient | None = None):
        self.url = url.rstrip("/")
        self.segredo = segredo
        self.http = http or httpx.AsyncClient(timeout=20)

    def _headers(self) -> dict:
        return {"X-Internal-Secret": self.segredo}

    async def consultar(self, telefone: str) -> dict | None:
        """{"vinculado": bool, "email": str|None} ou None se o gateway falhar."""
        try:
            r = await self.http.get(
                f"{self.url}/internal/whatsapp-vinculo/consultar", params={"telefone": telefone}, headers=self._headers()
            )
            r.raise_for_status()
            d = r.json()
            return {"vinculado": bool(d.get("vinculado")), "email": d.get("email")}
        except (httpx.HTTPError, ValueError) as e:
            log.warning("consulta do vinculo falhou: %s", type(e).__name__)
            return None

    async def solicitar(self, telefone: str, email: str, contato_id: int | None, conversa_id: int) -> str | None:
        """'enviado', 'limite' ou None (falha). 'enviado' tambem quando o e-mail nao tem conta."""
        try:
            r = await self.http.post(
                f"{self.url}/internal/whatsapp-vinculo/solicitar",
                json={"telefone": telefone, "email": email, "contato_id": contato_id, "conversa_id": conversa_id},
                headers=self._headers(),
            )
            r.raise_for_status()
            situacao = r.json().get("situacao")
            return situacao if situacao in ("enviado", "limite") else None
        except (httpx.HTTPError, ValueError) as e:
            log.error("pedido de validacao falhou: %s", type(e).__name__)
            return None

    async def conta(self, telefone: str) -> dict | None:
        """Numero validado: {"vinculado": True, "email": str, "conta": dict} com o resumo da conta (so leitura).
        Nao validado: {"vinculado": False, "email": None}. None se o gateway falhar."""
        try:
            r = await self.http.get(
                f"{self.url}/internal/whatsapp-vinculo/conta", params={"telefone": telefone}, headers=self._headers()
            )
            r.raise_for_status()
            d = r.json()
            if not d.get("vinculado"):
                return {"vinculado": False, "email": None}
            conta = d.get("conta")
            return {"vinculado": True, "email": d.get("email"), "conta": conta if isinstance(conta, dict) else None}
        except (httpx.HTTPError, ValueError) as e:
            log.warning("resumo da conta falhou: %s", type(e).__name__)
            return None

    async def registrar_chamado(self, telefone: str, conversa_id: int, assunto: str, descricao: str) -> int | None:
        """Registra a transferencia como chamado na conta (um por conversa). Numero do chamado ou None."""
        try:
            r = await self.http.post(
                f"{self.url}/internal/whatsapp-vinculo/chamado",
                json={"telefone": telefone, "conversa_id": conversa_id, "assunto": assunto, "descricao": descricao},
                headers=self._headers(),
            )
            r.raise_for_status()
            numero = r.json().get("numero")
            return numero if isinstance(numero, int) else None
        except (httpx.HTTPError, ValueError) as e:
            log.error("registro do chamado falhou: %s", type(e).__name__)
            return None
