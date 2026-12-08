"""Intermediario do botao ✨: testes sem rede (a OpenAI e um transporte falso do httpx)."""

import json
import unittest

import httpx

from app.assistente_ia import (
    FATOS, MARCA_SUGESTAO, AssistenteIA, enriquecer, fatos_da_empresa, pede_resposta_ao_cliente,
)

SUGESTAO = MARCA_SUGESTAO + ". The agent will send this message directly to the customer.\nOutput only the reply."
REFINAR = "You just performed a reply suggestion action for a customer support agent."
MELHORAR = "You are a writing assistant. Improve the message."


def pedido(sistema, papel="system"):
    return {
        "model": "gpt-4.1-mini",
        "messages": [{"role": papel, "content": sistema}, {"role": "user", "content": "User: quero saber sobre o calcmachine connect"}],
    }


class PlanosFalso:
    def __init__(self, texto="- CALC MACHINE CONNECT - MENSAL: R$ 99,70 por 30 dias"):
        self._texto = texto

    async def texto(self):
        return self._texto


class Fatos(unittest.TestCase):
    def test_pega_so_os_fatos_da_empresa(self):
        self.assertTrue(FATOS.startswith("## A empresa"))
        self.assertIn("Calc Machine Connect", FATOS)
        self.assertIn("calculistas.ensinoplus.com.br", FATOS)
        # Instrucoes do robo nao vao para o ✨.
        self.assertNotIn("passar_para_humano", FATOS)
        self.assertNotIn("Formato da sua saída", FATOS)
        self.assertNotIn("Validação do WhatsApp", FATOS)

    def test_base_sem_as_secoes_falha_alto(self):
        with self.assertRaises(ValueError):
            fatos_da_empresa("# outro arquivo")


class Classificacao(unittest.TestCase):
    def test_sugestao_e_refinar_sugestao_recebem_a_base(self):
        self.assertTrue(pede_resposta_ao_cliente(pedido(SUGESTAO)))
        self.assertTrue(pede_resposta_ao_cliente(pedido(REFINAR)))
        self.assertTrue(pede_resposta_ao_cliente(pedido(SUGESTAO, papel="developer")))
        self.assertTrue(pede_resposta_ao_cliente(pedido([{"type": "text", "text": SUGESTAO}])))

    def test_reescrever_e_outras_funcoes_nao_recebem(self):
        self.assertFalse(pede_resposta_ao_cliente(pedido(MELHORAR)))
        self.assertFalse(pede_resposta_ao_cliente({"messages": [{"role": "user", "content": SUGESTAO}]}))
        self.assertFalse(pede_resposta_ao_cliente({}))

    def test_enriquecer_acrescenta_no_fim_sem_mexer_no_original(self):
        original = pedido(SUGESTAO)
        novo = enriquecer(original, "## A empresa\nfatos", "- plano X")
        sistema = novo["messages"][0]["content"]
        self.assertTrue(sistema.startswith(SUGESTAO))
        self.assertIn("<informacoes_ensinoplus>\n## A empresa\nfatos", sistema)
        self.assertIn("- plano X", sistema)
        self.assertEqual(original["messages"][0]["content"], SUGESTAO)
        self.assertEqual(novo["messages"][1], original["messages"][1])

    def test_sem_precos_proibe_citar_valor(self):
        sistema = enriquecer(pedido(SUGESTAO), "fatos", None)["messages"][0]["content"]
        self.assertIn("NÃO cite valores", sistema)

    def test_conteudo_em_partes(self):
        novo = enriquecer(pedido([{"type": "text", "text": SUGESTAO}]), "fatos", None)
        partes = novo["messages"][0]["content"]
        self.assertEqual(len(partes), 2)
        self.assertIn("<informacoes_ensinoplus>", partes[1]["text"])


class Encaminhamento(unittest.IsolatedAsyncioTestCase):
    def montar(self, status=200):
        self.recebidos = []

        def responder(req: httpx.Request):
            self.recebidos.append(req)
            return httpx.Response(status, json={"choices": [{"message": {"role": "assistant", "content": "ok"}}]})

        http = httpx.AsyncClient(transport=httpx.MockTransport(responder))
        return AssistenteIA(PlanosFalso(), http=http, openai_url="https://openai.teste/")

    async def test_sugestao_vai_a_openai_com_a_base_e_a_mesma_chave(self):
        ia = self.montar()
        status, corpo, tipo = await ia.encaminhar("chat/completions", json.dumps(pedido(SUGESTAO)).encode(), "Bearer sk-teste")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(corpo)["choices"][0]["message"]["content"], "ok")
        self.assertIn("application/json", tipo)
        req = self.recebidos[0]
        self.assertEqual(str(req.url), "https://openai.teste/v1/chat/completions")
        self.assertEqual(req.headers["authorization"], "Bearer sk-teste")
        enviado = json.loads(req.content)
        self.assertIn("Calc Machine Connect", enviado["messages"][0]["content"])
        self.assertIn("R$ 99,70", enviado["messages"][0]["content"])
        self.assertEqual(enviado["model"], "gpt-4.1-mini")

    async def test_melhorar_texto_passa_sem_mudanca(self):
        ia = self.montar()
        original = pedido(MELHORAR)
        await ia.encaminhar("chat/completions", json.dumps(original).encode(), "Bearer sk-teste")
        self.assertEqual(json.loads(self.recebidos[0].content), original)

    async def test_erro_da_openai_volta_como_veio(self):
        ia = self.montar(status=401)
        status, _, _ = await ia.encaminhar("chat/completions", json.dumps(pedido(SUGESTAO)).encode(), "Bearer sk-velha")
        self.assertEqual(status, 401)

    async def test_caminho_desconhecido_e_json_invalido_nao_vao_a_openai(self):
        ia = self.montar()
        self.assertEqual((await ia.encaminhar("embeddings", b"{}", "Bearer x"))[0], 404)
        self.assertEqual((await ia.encaminhar("chat/completions", b"nao e json", "Bearer x"))[0], 400)
        self.assertEqual((await ia.encaminhar("chat/completions", b"[1]", "Bearer x"))[0], 400)
        self.assertEqual(self.recebidos, [])

    async def test_falha_de_rede_vira_502(self):
        def quebrar(req):
            raise httpx.ConnectError("sem rede")

        ia = AssistenteIA(PlanosFalso(), http=httpx.AsyncClient(transport=httpx.MockTransport(quebrar)))
        status, _, _ = await ia.encaminhar("chat/completions", json.dumps(pedido(SUGESTAO)).encode(), "Bearer x")
        self.assertEqual(status, 502)


class Rota(unittest.TestCase):
    def test_rota_exige_o_segredo(self):
        import os
        os.environ["WEBHOOK_SEGREDO"] = "segredo-de-teste"
        from importlib import reload

        from fastapi.testclient import TestClient

        from app import main
        reload(main)
        cliente = TestClient(main.app)
        self.assertEqual(cliente.post("/ia/errado/v1/chat/completions", json={}).status_code, 403)
        self.assertEqual(cliente.post("/ia/segredo-de-teste/v1/embeddings", json={}).status_code, 404)


if __name__ == "__main__":
    unittest.main()


class Destino(unittest.TestCase):
    def test_destino_padrao_e_o_9router_e_a_variavel_troca(self):
        import os

        from app import config
        os.environ.pop("IA_DESTINO_URL", None)
        self.assertEqual(config.carregar().ia_destino_url, "https://ensinoplus-9router.n697dr.easypanel.host")
        os.environ["IA_DESTINO_URL"] = "https://api.openai.com/"
        try:
            self.assertEqual(config.carregar().ia_destino_url, "https://api.openai.com")
        finally:
            os.environ.pop("IA_DESTINO_URL", None)


class PapelDasInstrucoes(unittest.IsolatedAsyncioTestCase):
    async def test_developer_vira_system_em_todos_os_pedidos(self):
        recebidos = []

        def responder(req):
            recebidos.append(json.loads(req.content))
            return httpx.Response(200, json={"choices": []})

        ia = AssistenteIA(PlanosFalso(), http=httpx.AsyncClient(transport=httpx.MockTransport(responder)))
        for sistema in (SUGESTAO, MELHORAR):
            await ia.encaminhar("chat/completions", json.dumps(pedido(sistema, papel="developer")).encode(), "Bearer x")
        self.assertEqual([r["messages"][0]["role"] for r in recebidos], ["system", "system"])
        self.assertIn("<informacoes_ensinoplus>", recebidos[0]["messages"][0]["content"])
        self.assertEqual(recebidos[1]["messages"][0]["content"], MELHORAR)
        self.assertEqual(recebidos[1]["messages"][1]["role"], "user")
