"""Servidor MCP da Central de Salas da Hill Valley Tech.

Transporte Streamable HTTP stateless (revisao 2026-07-28 da spec), endpoint
unico em /mcp na porta 7301. Expose tres tools, um resource e o ciclo completo
de MRTR (multi-round-trip) na tool de reserva:

    tools/call reservar_sala (conflito)
        -> resultType "input_required" com inputRequests (elicitation/create
           em form mode) e requestState selado
    cliente responde
        -> tools/call reservar_sala (id NOVO) com inputResponses e o
           requestState ecoado -> resultType "complete"

O requestState nao guarda estado no servidor: o pedido original viaja selado
dentro dele (HMAC/AEAD via RequestStateBoundary do SDK) e vale por 10 minutos.
A chave vem da variavel de ambiente REQUEST_STATE_SECRET.

Como o transporte e stateless, nao existe canal de volta: o servidor nunca
inicia request, ele apenas termina a resposta pedindo informacao.
"""

from __future__ import annotations

import json
import logging
import os
import sys
from datetime import datetime, time, timedelta, timezone
from pathlib import Path
from typing import Any

import uvicorn
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.context import Context
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.request_state import RequestStateSecurity
from mcp.shared.exceptions import MCPError
from mcp.types import ElicitRequest, ElicitRequestFormParams, InputRequiredResult
from mcp.types.jsonrpc import MISSING_REQUIRED_CLIENT_CAPABILITY
from pydantic import BaseModel

# ---------------------------------------------------------------------------
# Constantes de dominio e de protocolo
# ---------------------------------------------------------------------------

RAIZ_DO_REPO = Path(__file__).resolve().parent.parent
ARQUIVO_SALAS = RAIZ_DO_REPO / "dados" / "salas.json"
ARQUIVO_RESERVAS = RAIZ_DO_REPO / "dados" / "reservas.json"
ARQUIVO_POLITICA = RAIZ_DO_REPO / "dados" / "politica-de-uso.md"

FUSO_DE_SAO_PAULO = timezone(timedelta(hours=-3))
ABERTURA_DA_JANELA = time(8, 0)
FECHAMENTO_DA_JANELA = time(20, 0)
DURACAO_MAXIMA = timedelta(hours=2)
MAXIMO_DE_ALTERNATIVAS = 3

TTL_DO_REQUEST_STATE = 600.0  # 10 minutos (entre 5 e 30, como o enunciado pede)

CHAVE_DE_ELICITACAO = "__main__:escolha_de_sala"
MENSAGEM_DE_ELICITACAO = "A sala pedida esta ocupada nesse intervalo. Escolha uma alternativa."

NOME_DO_SERVIDOR = "central-de-salas"
VERSAO_DO_SERVIDOR = "1.0.0"

LOGGER = logging.getLogger("mcp.request")


# ---------------------------------------------------------------------------
# Dominio: salas, reservas e politica
# ---------------------------------------------------------------------------


class CentralDeSalas:
    """As cinco salas, as reservas em memoria e as regras de uso.

    Persistencia em memoria: reservas criadas durante a execucao sao visiveis
    para as consultas seguintes do mesmo processo e nao sobrevivem a um
    restart (a excecao, como manda o enunciado, e o estado que viaja selado
    no requestState).
    """

    def __init__(self) -> None:
        self._salas: list[dict[str, Any]] = json.loads(ARQUIVO_SALAS.read_text(encoding="utf-8-sig"))
        self._reservas: list[dict[str, Any]] = json.loads(ARQUIVO_RESERVAS.read_text(encoding="utf-8-sig"))
        maior = max(int(r["id"].rsplit("-", 1)[1]) for r in self._reservas) if self._reservas else 0
        self._proximo_numero = maior + 1

    def todas(self) -> list[dict[str, Any]]:
        return list(self._salas)

    def obter(self, sala_id: str) -> dict[str, Any] | None:
        return next((s for s in self._salas if s["id"] == sala_id), None)

    def conflitos(self, sala_id: str, inicio: datetime, fim: datetime) -> list[dict[str, Any]]:
        """Reservas da sala que se sobrepoem ao intervalo [inicio, fim)."""
        resultado: list[dict[str, Any]] = []
        for reserva in self._reservas:
            if reserva["sala"] != sala_id:
                continue
            outra_inicio = datetime.fromisoformat(reserva["inicio"])
            outra_fim = datetime.fromisoformat(reserva["fim"])
            if inicio < outra_fim and outra_inicio < fim:
                resultado.append(reserva)
        return resultado

    def alternativas(self, sala_pedida: str, inicio: datetime, fim: datetime) -> list[str]:
        """Salas livres no intervalo com capacidade >= a da pedida.

        No maximo tres, ordenadas por capacidade crescente e, em empate, por
        id em ordem alfabetica (decisao de produto fechada no enunciado).
        """
        pedida = self.obter(sala_pedida)
        if pedida is None:
            return []
        candidatas = [s for s in self._salas if s["capacidade"] >= pedida["capacidade"]]
        livres = [s for s in candidatas if not self.conflitos(s["id"], inicio, fim)]
        livres.sort(key=lambda s: (s["capacidade"], s["id"]))
        return [s["id"] for s in livres[:MAXIMO_DE_ALTERNATIVAS]]

    def criar_reserva(self, sala: str, inicio: str, fim: str, responsavel: str) -> dict[str, Any]:
        numero = self._proximo_numero
        self._proximo_numero += 1
        reserva = {
            "id": f"res-{numero:04d}",
            "sala": sala,
            "inicio": inicio,
            "fim": fim,
            "responsavel": responsavel,
        }
        self._reservas.append(reserva)
        return reserva


def _versao_da_politica(texto: str) -> str:
    primeira_linha = texto.splitlines()[0]
    return primeira_linha.split(":", 1)[1].strip()


POLITICA_DE_USO = ARQUIVO_POLITICA.read_text(encoding="utf-8-sig")
VERSAO_DA_POLITICA = _versao_da_politica(POLITICA_DE_USO)

CENTRAL = CentralDeSalas()


# ---------------------------------------------------------------------------
# Validacoes (as mensagens exatas sao contrato com o validador)
# ---------------------------------------------------------------------------


def validar_pedido(sala: str, inicio: str, fim: str) -> tuple[datetime, datetime]:
    """Sala existe, intervalo valido, duracao e janela de uso dentro da politica."""
    if CENTRAL.obter(sala) is None:
        raise ToolError(f"Sala inexistente: {sala}")
    try:
        dt_inicio = datetime.fromisoformat(inicio)
        dt_fim = datetime.fromisoformat(fim)
    except ValueError:
        raise ToolError("Intervalo invalido: fim deve ser posterior a inicio") from None
    if dt_fim <= dt_inicio:
        raise ToolError("Intervalo invalido: fim deve ser posterior a inicio")
    if dt_fim - dt_inicio > DURACAO_MAXIMA:
        raise ToolError("Duracao acima do limite: a politica permite no maximo 2 horas")
    hora_inicio = dt_inicio.astimezone(FUSO_DE_SAO_PAULO).time()
    hora_fim = dt_fim.astimezone(FUSO_DE_SAO_PAULO).time()
    if hora_inicio < ABERTURA_DA_JANELA or hora_fim > FECHAMENTO_DA_JANELA:
        raise ToolError("Fora da janela de uso: a politica permite reservas entre 08:00 e 20:00")
    return dt_inicio, dt_fim


# ---------------------------------------------------------------------------
# Modelos de entrada e saida das tools (o outputSchema nasce daqui)
# ---------------------------------------------------------------------------


class SalaOut(BaseModel):
    id: str
    nome: str
    capacidade: int
    recursos: list[str]


class ListaDeSalas(BaseModel):
    salas: list[SalaOut]


class ConflitoOut(BaseModel):
    id: str
    inicio: str
    fim: str
    responsavel: str


class DisponibilidadeOut(BaseModel):
    sala: str
    livre: bool
    conflitos: list[ConflitoOut]


class ReservaOut(BaseModel):
    reserva: str | None = None
    reservado: bool = True
    sala: str | None = None
    inicio: str | None = None
    fim: str | None = None
    responsavel: str | None = None
    politica: str | None = None
    motivo: str | None = None


# ---------------------------------------------------------------------------
# O ciclo de MRTR na tool de reserva
# ---------------------------------------------------------------------------


def _exigir_elicitation_em_form_mode(ctx: Context) -> None:
    """Recusar com -32021 quem nao declarou elicitation em form mode.

    A capability viaja em io.modelcontextprotocol/clientCapabilities, dentro do
    _meta de cada request (a negociacao e por request, nao por sessao).
    """
    capabilities = ctx.client_capabilities
    if (
        capabilities is not None
        and capabilities.elicitation is not None
        and capabilities.elicitation.form is not None
    ):
        return
    raise MCPError(
        code=MISSING_REQUIRED_CLIENT_CAPABILITY,
        message=(
            "Client did not declare the form elicitation capability required by "
            f"resolver {CHAVE_DE_ELICITACAO!r}"
        ),
        data={"requiredCapabilities": {"elicitation": {"form": {}}}},
    )


def _estado_selado(plaintext: str | None) -> dict[str, Any]:
    """Decodifica o pedido guardado dentro do requestState (ja unsealado)."""
    if not plaintext:
        raise ToolError("Retry sem requestState: nao ha pedido selado para concluir")
    try:
        estado = json.loads(plaintext)
    except ValueError:
        raise ToolError("requestState ilegivel: o pedido selado nao decodifica") from None
    if not isinstance(estado, dict) or "alternativas" not in estado:
        raise ToolError("requestState ilegivel: o pedido selado nao decodifica")
    return estado


def _perguntar_de_novo(estado: dict[str, Any]) -> InputRequiredResult:
    """Reemite a elicitation com as alternativas seladas no requestState."""
    return _input_required(estado)


def _input_required(estado: dict[str, Any]) -> InputRequiredResult:
    alternativas: list[str] = estado["alternativas"]
    return InputRequiredResult(
        input_requests={
            CHAVE_DE_ELICITACAO: ElicitRequest(
                params=ElicitRequestFormParams(
                    message=MENSAGEM_DE_ELICITACAO,
                    requested_schema={
                        "type": "object",
                        "properties": {
                            "sala": {
                                "type": "string",
                                "title": "Sala",
                                "description": "Sala alternativa escolhida",
                                "enum": alternativas,
                            }
                        },
                        "required": ["sala"],
                    },
                )
            )
        },
        request_state=json.dumps(estado, separators=(",", ":")),
    )


def _concluir_reserva(sala: str, inicio: str, fim: str, responsavel: str) -> ReservaOut:
    reserva = CENTRAL.criar_reserva(sala, inicio, fim, responsavel)
    return ReservaOut(
        reserva=reserva["id"],
        reservado=True,
        sala=sala,
        inicio=inicio,
        fim=fim,
        responsavel=responsavel,
        politica=VERSAO_DA_POLITICA,
        motivo=None,
    )


def _concluir_apos_resposta(ctx: Context) -> ReservaOut | InputRequiredResult:
    """O retry: ler inputResponses e o requestState e concluir a operacao.

    O RequestStateBoundary do SDK ja verificou a integridade do requestState
    (HMAC/AEAD, expiracao e vinculo com os argumentos reenviados) e entregou
    o plaintext em ctx.request_state. O pedido selado governa: os argumentos
    reenviados pelo cliente nao sao confiaveis e nunca tomam efeito aqui.
    """
    respostas = ctx.input_responses or {}
    resposta = respostas.get(CHAVE_DE_ELICITACAO)

    if resposta is None:
        # Resposta para uma chave que nao foi a perguntada: re-pergunta.
        return _perguntar_de_novo(_estado_selado(ctx.request_state))

    if resposta.action in ("decline", "cancel"):
        # Recusa conclui normalmente, sem isError e sem reserva.
        return ReservaOut(reservado=False, motivo="recusado")

    # action == "accept": a escolha precisa caber no enum que foi selado.
    estado = _estado_selado(ctx.request_state)
    escolha = (resposta.content or {}).get("sala")
    if not isinstance(escolha, str) or escolha not in estado["alternativas"]:
        return _perguntar_de_novo(estado)
    return _concluir_reserva(escolha, estado["inicio"], estado["fim"], estado["responsavel"])


# ---------------------------------------------------------------------------
# As tres tools
# ---------------------------------------------------------------------------


def listar_salas() -> ListaDeSalas:
    """Lista todas as salas com capacidade e recursos."""
    return ListaDeSalas(salas=[SalaOut(**s) for s in CENTRAL.todas()])


def consultar_disponibilidade(sala: str, inicio: str, fim: str) -> DisponibilidadeOut:
    """Diz se uma sala esta livre no intervalo, e quais reservas conflitam."""
    dt_inicio, dt_fim = validar_pedido(sala, inicio, fim)
    conflitos = CENTRAL.conflitos(sala, dt_inicio, dt_fim)
    return DisponibilidadeOut(
        sala=sala,
        livre=not conflitos,
        conflitos=[ConflitoOut(id=c["id"], inicio=c["inicio"], fim=c["fim"], responsavel=c["responsavel"]) for c in conflitos],
    )


async def reservar_sala(
    sala: str,
    inicio: str,
    fim: str,
    responsavel: str,
    ctx: Context,
) -> ReservaOut | InputRequiredResult:
    """Reserva uma sala. Se o intervalo estiver ocupado, pergunta qual alternativa usar."""
    # Retry do ciclo de MRTR: o cliente voltou com inputResponses e o
    # requestState ecoado. O servidor reconstrui o pedido a partir do
    # proprio requestState e conclui a operacao.
    if ctx.input_responses:
        return _concluir_apos_resposta(ctx)

    # Primeira rodada: validacoes de sala e de politica (mesmos erros da consulta).
    dt_inicio, dt_fim = validar_pedido(sala, inicio, fim)

    conflitos = CENTRAL.conflitos(sala, dt_inicio, dt_fim)
    if not conflitos:
        return _concluir_reserva(sala, inicio, fim, responsavel)

    alternativas = CENTRAL.alternativas(sala, dt_inicio, dt_fim)
    if not alternativas:
        # Sem alternativa possivel nao ha elicitation: erro de execucao.
        raise ToolError("Sem alternativas disponiveis no intervalo")

    # Vai perguntar: exige que este cliente tenha declarado a capability.
    _exigir_elicitation_em_form_mode(ctx)

    # O pedido inteiro viaja selado no requestState: o servidor nao guarda
    # nada em memoria entre o input_required e o retry.
    estado = {
        "sala": sala,
        "inicio": inicio,
        "fim": fim,
        "responsavel": responsavel,
        "alternativas": alternativas,
    }
    return _input_required(estado)


def politica_de_uso() -> str:
    """A politica de uso das salas, com a versao na primeira linha."""
    return POLITICA_DE_USO


# ---------------------------------------------------------------------------
# Log de cada request no stderr (metodo, id e traceparent)
# ---------------------------------------------------------------------------


class LogDeRequests:
    """Middleware ASGI que registra no stderr cada request MCP recebido.

    Roda por fora da app Starlette, antes da escada de classificacao, para
    registrar inclusive requests que a propria escada recusar.
    """

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: dict, receive: Any, send: Any) -> None:
        if scope.get("type") != "http" or scope.get("method") != "POST":
            await self.app(scope, receive, send)
            return

        corpo = bytearray()
        recebidas: list[dict] = []
        while True:
            mensagem = await receive()
            recebidas.append(mensagem)
            if mensagem["type"] == "http.request":
                corpo.extend(mensagem.get("body", b""))
                if not mensagem.get("more_body", False):
                    break
            else:
                break

        metodo, identificador, traceparent = "-", "-", "-"
        try:
            dados = json.loads(corpo.decode("utf-8")) if corpo else {}
            metodo = str(dados.get("method", "-"))
            identificador = str(dados.get("id", "-"))
            meta = (dados.get("params") or {}).get("_meta") or {}
            traceparent = str(meta.get("traceparent", "-"))
        except (ValueError, UnicodeDecodeError, AttributeError):
            pass
        LOGGER.info("method=%s id=%s traceparent=%s", metodo, identificador, traceparent)

        indice = 0

        async def receive_de_volta() -> dict:
            nonlocal indice
            if indice < len(recebidas):
                mensagem = recebidas[indice]
                indice += 1
                return mensagem
            return {"type": "http.disconnect"}

        await self.app(scope, receive_de_volta, send)


# ---------------------------------------------------------------------------
# Montagem e subida
# ---------------------------------------------------------------------------


def criar_app(secret: str) -> Any:
    servidor = MCPServer(
        name=NOME_DO_SERVIDOR,
        version=VERSAO_DO_SERVIDOR,
        request_state_security=RequestStateSecurity(keys=[secret], ttl=TTL_DO_REQUEST_STATE),
    )
    servidor.tool()(listar_salas)
    servidor.tool()(consultar_disponibilidade)
    servidor.tool()(reservar_sala)
    servidor.resource("politica://uso", name="Politica de uso", mime_type="text/markdown")(politica_de_uso)

    app_starlette = servidor.streamable_http_app(
        streamable_http_path="/mcp",
        stateless_http=True,
        json_response=True,
    )
    return LogDeRequests(app_starlette)


def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
        stream=sys.stderr,
    )
    secret = os.environ.get("REQUEST_STATE_SECRET", "")
    if len(secret.encode("utf-8")) < 32:
        print(
            "REQUEST_STATE_SECRET ausente ou com menos de 32 bytes de aleatoriedade.",
            file=sys.stderr,
        )
        print(
            'Gere uma com: python -c "import secrets; print(secrets.token_hex(32))"',
            file=sys.stderr,
        )
        raise SystemExit(2)

    app = criar_app(secret)
    porta = int(os.environ.get("MCP_PORT", "7301"))
    host = os.environ.get("MCP_HOST", "127.0.0.1")
    print(f"servidor MCP {NOME_DO_SERVIDOR} subindo em http://{host}:{porta}/mcp", file=sys.stderr)
    uvicorn.run(app, host=host, port=porta, log_level="warning")


if __name__ == "__main__":
    main()
