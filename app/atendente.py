"""Regras do atendimento: quais eventos tratar, espera, limite e o que publicar no Chatwoot."""

import asyncio
import json
import logging
import time
from collections import defaultdict, deque

from .cerebro import SITUACAO_INDISPONIVEL, Cerebro, Decisao
from .chatwoot import Chatwoot, Contato
from .config import Config
from .planos import Planos
from .vinculo import Vinculo, mascarar_email, normalizar_email

log = logging.getLogger("atendente")

PREFIXO_SUGESTAO = "🤖 Sugestão do Atendente EnsinoPlus (o cliente NÃO viu):\n\n"
PREFIXO_HUMANO = "🤖 Atendente EnsinoPlus: este cliente precisa de uma pessoa da equipe.\nMotivo: "
PREFIXO_VALIDACAO = "🔐 Validação do WhatsApp: "

# Mensagens fixas da validacao (nunca escritas pelo modelo). A de envio e a mesma com ou sem conta para o e-mail.
MENSAGEM_LINK_ENVIADO = (
    "Pronto! Se houver uma conta da Suite com esse e-mail, enviamos para ele um link para confirmar este número. "
    "Abra o e-mail, entre com a sua conta e toque em *Sim, este número é meu*. O link vale por 30 minutos."
)
MENSAGEM_LIMITE = (
    "Já foram feitos vários pedidos de validação para este número ou e-mail hoje. "
    "Por segurança, tente de novo amanhã, por favor."
)
MENSAGEM_EMAIL_INVALIDO = "Não consegui reconhecer esse e-mail. Pode conferir e enviar de novo, por favor?"
# Numero validado: a transferencia tambem vira chamado na conta (o cliente ve o numero depois, pelo WhatsApp ou na IA).
MENSAGEM_CHAMADO = "Seu atendimento foi registrado na sua conta como chamado nº {numero}."
TAMANHO_MAX_DADOS_CONTA = 6000


def dados_da_conta(consulta: dict | None) -> str | None:
    """Resumo da conta (so numero validado) em JSON para o modelo. Nunca leva o e-mail."""
    if not consulta or not consulta.get("vinculado") or not isinstance(consulta.get("conta"), dict):
        return None
    texto = json.dumps(consulta["conta"], ensure_ascii=False, indent=1)
    return texto if len(texto) <= TAMANHO_MAX_DADOS_CONTA else None


def situacao_do_numero(consulta: dict | None) -> str:
    """Texto para o modelo. Nunca leva o e-mail inteiro."""
    if consulta is None:
        return SITUACAO_INDISPONIVEL
    if consulta.get("vinculado"):
        return f"VALIDADO: o número está ligado à conta da Suite {mascarar_email(consulta.get('email') or '')}."
    return "NÃO validado. Se fizer sentido (veja as regras), ofereça a validação."


def evento_relevante(ev: dict, cfg: Config) -> int | None:
    """Devolve o id da conversa se o evento for uma mensagem nova do cliente numa caixa atendida."""
    if ev.get("event") != "message_created":
        return None
    if ev.get("message_type") not in ("incoming", 0):
        return None
    if ev.get("private"):
        return None
    conversa = ev.get("conversation") or {}
    inbox_id = (ev.get("inbox") or {}).get("id") or conversa.get("inbox_id")
    if inbox_id not in cfg.inbox_ids:
        return None
    if conversa.get("status") == "resolved":
        return None
    return conversa.get("id")


def tem_atendente_humano(ev: dict) -> bool:
    meta = (ev.get("conversation") or {}).get("meta") or {}
    responsavel = meta.get("assignee") or {}
    return bool(responsavel) and responsavel.get("type", "user") == "user"


class Atendente:
    def __init__(
        self, cfg: Config, chatwoot: Chatwoot, cerebro: Cerebro, planos: Planos,
        relogio=time.monotonic, vinculo: Vinculo | None = None,
    ):
        self.cfg = cfg
        self.chatwoot = chatwoot
        self.cerebro = cerebro
        self.planos = planos
        self.relogio = relogio
        self.vinculo = vinculo  # None = validacao do WhatsApp desligada
        self._pendentes: dict[int, asyncio.Task] = {}
        self._respostas: dict[int, deque] = defaultdict(deque)

    def receber(self, ev: dict) -> bool:
        """Chamado pelo webhook. Agenda a resposta e devolve na hora."""
        if self.cfg.modo == "desligado":
            return False
        conversa_id = evento_relevante(ev, self.cfg)
        if conversa_id is None:
            return False
        if self.cfg.modo == "automatico" and tem_atendente_humano(ev):
            # Uma pessoa assumiu a conversa: o robo nao fala por cima dela.
            return False
        anterior = self._pendentes.get(conversa_id)
        if anterior and not anterior.done():
            anterior.cancel()  # cliente mandou outra mensagem: recomeca a espera
        self._pendentes[conversa_id] = asyncio.create_task(self._depois_da_espera(conversa_id))
        return True

    async def _depois_da_espera(self, conversa_id: int) -> None:
        try:
            await asyncio.sleep(self.cfg.espera_segundos)
            await self.atender(conversa_id)
        except asyncio.CancelledError:
            pass
        except Exception:
            log.exception("falha ao atender a conversa %s", conversa_id)
        finally:
            if self._pendentes.get(conversa_id) is asyncio.current_task():
                self._pendentes.pop(conversa_id, None)

    def _dentro_do_limite(self, conversa_id: int) -> bool:
        agora = self.relogio()
        fila = self._respostas[conversa_id]
        while fila and agora - fila[0] > 3600:
            fila.popleft()
        if len(fila) >= self.cfg.max_respostas_por_hora:
            return False
        fila.append(agora)
        return True

    async def atender(self, conversa_id: int) -> Decisao | None:
        mensagens = await self.chatwoot.mensagens(conversa_id, self.cfg.historico_max_mensagens)
        if not mensagens or mensagens[-1].autor != "cliente":
            return None  # alguem ja respondeu durante a espera
        if self.cfg.modo == "automatico" and any(
            m.autor == "nota_interna" and m.texto.startswith(PREFIXO_HUMANO) for m in mensagens
        ):
            return None  # conversa ja transferida para a equipe: o robo nao volta a falar
        if not self._dentro_do_limite(conversa_id):
            log.warning("conversa %s atingiu o limite de respostas por hora", conversa_id)
            return None
        contato, consulta = await self._numero(conversa_id)
        decisao = await self.cerebro.decidir(
            mensagens, await self.planos.texto(), situacao_do_numero(consulta), dados_da_conta(consulta)
        )
        log.info("conversa %s: %s (%s)", conversa_id, decisao.acao, decisao.motivo)
        await self.publicar(conversa_id, decisao, contato, consulta)
        return decisao

    async def _numero(self, conversa_id: int) -> tuple[Contato | None, dict | None]:
        """Contato da conversa e a situacao da validacao do numero. (None, None) quando nao da para saber."""
        if not self.vinculo:
            return None, None
        try:
            contato = await self.chatwoot.contato(conversa_id)
        except Exception as e:
            log.warning("conversa %s: nao consegui ler o contato (%s)", conversa_id, type(e).__name__)
            return None, None
        if not contato or not contato.telefone:
            return contato, None
        # O resumo da conta ja diz se o numero esta validado; se ele falhar, ao menos a situacao do numero.
        consulta = await self.vinculo.conta(contato.telefone)
        if consulta is None:
            consulta = await self.vinculo.consultar(contato.telefone)
        return contato, consulta

    async def _pedir_validacao(self, conversa_id: int, d: Decisao, contato: Contato | None, consulta: dict | None) -> Decisao | None:
        """Envia o link (modo automatico). Devolve uma Decisao de transferencia se nao der para seguir."""
        if not self.vinculo or not contato or not contato.telefone or consulta is None:
            return Decisao("passar_para_humano", "", "Cliente quer validar o WhatsApp, mas a validação está indisponível agora.")
        email = normalizar_email(d.email)
        if self.cfg.modo == "sugestao":
            await self.chatwoot.enviar(
                conversa_id,
                PREFIXO_VALIDACAO + f"o cliente pediu para validar este número com o e-mail {d.email or '(não informado)'}. "
                "No modo sugestão o link não é enviado automaticamente.",
                privada=True,
            )
            return None
        if not email:
            await self.chatwoot.enviar(conversa_id, MENSAGEM_EMAIL_INVALIDO, privada=False)
            return None
        situacao = await self.vinculo.solicitar(contato.telefone, email, contato.id, conversa_id)
        if situacao is None:
            return Decisao("passar_para_humano", "", "Falha ao enviar o link de validação do WhatsApp; o cliente estava validando o número.")
        if situacao == "limite":
            await self.chatwoot.enviar(conversa_id, MENSAGEM_LIMITE, privada=False)
            await self.chatwoot.enviar(conversa_id, PREFIXO_VALIDACAO + "limite diário de pedidos atingido.", privada=True)
            return None
        await self.chatwoot.enviar(conversa_id, MENSAGEM_LINK_ENVIADO, privada=False)
        await self.chatwoot.enviar(conversa_id, PREFIXO_VALIDACAO + f"link pedido para o e-mail {email}.", privada=True)
        return None

    async def _registrar_chamado(
        self, conversa_id: int, motivo: str, contato: Contato | None, consulta: dict | None
    ) -> int | None:
        """Numero validado: a transferencia vira chamado na conta (um por conversa). None quando nao se aplica ou falha."""
        if not self.vinculo or not contato or not contato.telefone or not consulta or not consulta.get("vinculado"):
            return None
        descricao = motivo.split("\nWhatsApp validado:")[0].strip() or "Atendimento pelo WhatsApp"
        assunto = descricao.splitlines()[0][:110]
        return await self.vinculo.registrar_chamado(
            contato.telefone, conversa_id, f"WhatsApp: {assunto}", f"Transferido pelo atendente do WhatsApp. {descricao}"
        )

    async def publicar(self, conversa_id: int, d: Decisao, contato: Contato | None = None, consulta: dict | None = None) -> None:
        if d.acao == "nao_responder":
            return
        if d.acao == "pedir_validacao":
            transferir = await self._pedir_validacao(conversa_id, d, contato, consulta)
            if transferir is None:
                return
            d = transferir
        if d.acao == "passar_para_humano" and consulta and consulta.get("vinculado"):
            # A equipe ja recebe a conta confirmada (o e-mail inteiro so vai em nota interna).
            d = Decisao(d.acao, d.resposta, f"{d.motivo or 'não informado'}\nWhatsApp validado: conta {consulta.get('email')}")
        if d.acao == "responder" and not d.resposta:
            # Resposta vazia nao e uma resposta: na duvida, transfere.
            d = Decisao("passar_para_humano", "", d.motivo or "Resposta automática vazia.")
        if self.cfg.modo == "sugestao":
            if d.acao == "passar_para_humano":
                nota = (PREFIXO_HUMANO + (d.motivo or "não informado")
                        + "\n\nSugestão de mensagem ao cliente:\n" + self.cfg.mensagem_transferencia)
            else:
                nota = PREFIXO_SUGESTAO + d.resposta
            await self.chatwoot.enviar(conversa_id, nota, privada=True)
            return
        # modo automatico
        if d.acao == "responder":
            await self.chatwoot.enviar(conversa_id, d.resposta, privada=False)
            return
        # passar_para_humano: mensagem fixa (nunca texto do modelo), nota, atribuicao e fila aberta
        await self.chatwoot.enviar(conversa_id, self.cfg.mensagem_transferencia, privada=False)
        motivo = d.motivo or "não informado"
        numero = await self._registrar_chamado(conversa_id, motivo, contato, consulta)
        if numero:
            await self.chatwoot.enviar(conversa_id, MENSAGEM_CHAMADO.format(numero=numero), privada=False)
            motivo += f"\nChamado #{numero} registrado na conta (fecha sozinho quando esta conversa for resolvida)."
        await self.chatwoot.enviar(conversa_id, PREFIXO_HUMANO + motivo, privada=True)
        if self.cfg.atendente_humano_id:
            try:
                await self.chatwoot.atribuir(conversa_id, self.cfg.atendente_humano_id)
            except Exception as e:
                # Nao deixa a falha passar em silencio nem impedir a conversa de ficar aberta para a equipe.
                log.exception("conversa %s: falha ao atribuir ao agente %s", conversa_id, self.cfg.atendente_humano_id)
                await self.chatwoot.enviar(
                    conversa_id,
                    f"🤖 Atendente EnsinoPlus: não consegui atribuir esta conversa ao agente "
                    f"{self.cfg.atendente_humano_id} ({type(e).__name__}). Confira ATENDENTE_HUMANO_ID.",
                    privada=True,
                )
        else:
            log.warning("conversa %s transferida sem atribuicao: ATENDENTE_HUMANO_ID vazio", conversa_id)
        await self.chatwoot.abrir_para_equipe(conversa_id)
