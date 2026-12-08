"""O agente como servidor A2A: profundidade por dentro, alcance por fora.

Por dentro, e um host MCP que descobre as tools do servidor de salas e dirige
o ciclo de MRTR a mao. Por fora, e um servidor A2A v1.0 (JSON-RPC 2.0 sobre
HTTP) que publica o Agent Card em /.well-known/agent-card.json e atende
SendMessage e GetTask em /a2a.

A PONTE mora em dois pontos deste arquivo:

1. `_executar_pedido` / `_retomar_task`: quando o servidor MCP responde
   `input_required`, a Task vai para TASK_STATE_INPUT_REQUIRED com a linha
   `alternativas: ...` e o `requestState` fica guardado ligado aquela Task.
2. `_retomar_task`: quando o cliente A2A responde com `escolha=...`, o agente
   repete o tools/call ORIGINAL (id de JSON-RPC novo, argumentos originais)
   levando `inputResponses` e o requestState ecoado sem modificacao.

O agente nao implementa regra de negocio de sala: conflito, politica e
alternativas sao decisao do servidor MCP. O agente so traduz protocolo.
"""

from __future__ import annotations

import json
import logging
import os
import re
import secrets
import sys
from contextlib import asynccontextmanager
from typing import Any

import uvicorn
from mcp.shared.exceptions import MCPError
from mcp.types import CallToolResult, ElicitRequest, InputRequiredResult
from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.routing import Route

from mcp_host import HostMCP, novo_traceparent

LOGGER = logging.getLogger("agente")

# ---------------------------------------------------------------------------
# Estados de Task (A2A v1.0)
# ---------------------------------------------------------------------------

SUBMETIDA = "TASK_STATE_SUBMITTED"
TRABALHANDO = "TASK_STATE_WORKING"
AGUARDANDO_INPUT = "TASK_STATE_INPUT_REQUIRED"
CONCLUIDA = "TASK_STATE_COMPLETED"
FALHOU = "TASK_STATE_FAILED"
CANCELADA = "TASK_STATE_CANCELED"
TERMINAIS = {CONCLUIDA, FALHOU, CANCELADA}

REGEX_DO_PEDIDO = re.compile(
    r"^reservar\s+sala=(\S+)\s+inicio=(\S+)\s+fim=(\S+)\s+responsavel=(.+?)\s*$"
)
REGEX_DA_ESCOLHA = re.compile(r"^escolha=(\S+)$")


class ErroA2A(Exception):
    """Erro de JSON-RPC devolvido ao cliente A2A."""

    def __init__(self, code: int, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


# ---------------------------------------------------------------------------
# Agent Card (identidade publica, na forma da v1.0)
# ---------------------------------------------------------------------------


def montar_card(url_do_endpoint: str) -> dict[str, Any]:
    return {
        "name": "Central de Salas",
        "description": "Reserva salas de reuniao da Hill Valley Tech.",
        "provider": {
            "organization": "Hill Valley Tech",
            "url": "https://hillvalley.example",
        },
        "version": "1.0.0",
        "supportedInterfaces": [
            {
                "url": url_do_endpoint,
                "protocolBinding": "JSONRPC",
                "protocolVersion": "1.0",
            }
        ],
        "capabilities": {
            "streaming": False,
            "pushNotifications": False,
            "extendedAgentCard": False,
        },
        "defaultInputModes": ["text/plain"],
        "defaultOutputModes": ["text/plain"],
        "skills": [
            {
                "id": "reservar-sala",
                "name": "Reservar sala",
                "description": "Reserva uma sala em um intervalo. Se houver conflito, pergunta qual alternativa usar.",
                "tags": ["salas", "agenda"],
                "inputModes": ["text/plain"],
                "outputModes": ["text/plain"],
                "examples": [
                    "reservar sala=sala-garagem inicio=2026-11-03T14:00:00-03:00 fim=2026-11-03T15:00:00-03:00 responsavel=Marty"
                ],
            }
        ],
    }


# ---------------------------------------------------------------------------
# Task: identidade, estado e produto
# ---------------------------------------------------------------------------


class Tarefa:
    """Uma Task A2A com historico, artifacts e o estado da ponte.

    Os campos `pedido`, `request_state`, `chave_de_elicitation` e
    `alternativas` sao internos: nunca aparecem no card, no artifact nem em
    nenhuma resposta devolvida ao cliente A2A.
    """

    def __init__(self, traceparent: str) -> None:
        self.id = f"task-{secrets.token_hex(6)}"
        self.context_id = f"ctx-{secrets.token_hex(6)}"
        self.estado = SUBMETIDA
        self.historico: list[dict[str, Any]] = []
        self.artifacts: list[dict[str, Any]] = []
        self.mensagem_de_status: dict[str, Any] | None = None
        # estado interno da ponte (nunca serializado)
        self.traceparent = traceparent
        self.pedido: dict[str, str] | None = None
        self.request_state: str | None = None
        self.chave_de_elicitation: str | None = None
        self.alternativas: list[str] = []

    # -- historico ---------------------------------------------------------

    def _registrar(self, role: str, texto: str, *, com_contexto: bool) -> dict[str, Any]:
        mensagem: dict[str, Any] = {
            "messageId": f"msg-{secrets.token_hex(6)}",
            "role": role,
            "parts": [{"text": texto}],
        }
        mensagem["taskId"] = self.id
        if com_contexto:
            mensagem["contextId"] = self.context_id
        self.historico.append(mensagem)
        return mensagem

    def registrar_do_usuario(self, texto: str) -> None:
        mensagem: dict[str, Any] = {
            "messageId": f"msg-{secrets.token_hex(6)}",
            "role": "ROLE_USER",
            "parts": [{"text": texto}],
        }
        mensagem["taskId"] = self.id
        self.historico.append(mensagem)

    def responder(self, texto: str) -> None:
        """Guarda a mensagem do agente no historico e no status da Task."""
        mensagem = self._registrar("ROLE_AGENT", texto, com_contexto=True)
        self.mensagem_de_status = mensagem

    # -- serializacao publica (o requestState nunca aparece aqui) ----------

    def como_dict(self) -> dict[str, Any]:
        status: dict[str, Any] = {"state": self.estado}
        if self.mensagem_de_status is not None:
            status["message"] = self.mensagem_de_status
        return {
            "id": self.id,
            "contextId": self.context_id,
            "status": status,
            "history": self.historico,
            "artifacts": self.artifacts,
        }


# ---------------------------------------------------------------------------
# O tradutor de protocolo: resultado MCP -> estado da Task
# ---------------------------------------------------------------------------


class Agente:
    """Conecta o servidor A2A ao host MCP e costura a ponte."""

    def __init__(self, host: HostMCP) -> None:
        self.host = host
        self.tasks: dict[str, Tarefa] = {}

    # -- SendMessage -------------------------------------------------------

    async def receber_mensagem(self, params: dict[str, Any], traceparent_do_header: str | None) -> dict[str, Any]:
        mensagem = params.get("message")
        if not isinstance(mensagem, dict):
            raise ErroA2A(-32602, "SendMessage exige params.message")
        texto = " ".join(
            parte.get("text", "")
            for parte in mensagem.get("parts") or []
            if isinstance(parte, dict)
        ).strip()

        task_id = mensagem.get("taskId")
        if task_id:
            return await self._continuar(str(task_id), texto)
        return await self._abrir(texto, traceparent_do_header)

    async def _abrir(self, texto: str, traceparent_do_header: str | None) -> dict[str, Any]:
        task = Tarefa(traceparent_do_header or novo_traceparent())
        self.tasks[task.id] = task
        task.registrar_do_usuario(texto)
        task.estado = TRABALHANDO
        LOGGER.info(
            "task=%s aberta traceparent=%s", task.id, task.traceparent
        )
        await self._executar_pedido(task, texto)
        return task.como_dict()

    async def _continuar(self, task_id: str, texto: str) -> dict[str, Any]:
        task = self.tasks.get(task_id)
        if task is None:
            raise ErroA2A(-32001, f"Task inexistente: {task_id}")
        if task.estado in TERMINAIS:
            raise ErroA2A(
                -32002,
                f"Task {task_id} esta em estado terminal {task.estado} e nao aceita novas mensagens",
            )
        task.registrar_do_usuario(texto)
        await self._retomar_task(task, texto)
        return task.como_dict()

    # -- GetTask -----------------------------------------------------------

    def obter_task(self, params: dict[str, Any]) -> dict[str, Any]:
        task_id = params.get("id")
        if not isinstance(task_id, str):
            raise ErroA2A(-32602, "GetTask exige params.id")
        task = self.tasks.get(task_id)
        if task is None:
            raise ErroA2A(-32001, f"Task inexistente: {task_id}")
        return task.como_dict()

    # -- A PONTE -----------------------------------------------------------
    # Aqui o input_required do MCP vira TASK_STATE_INPUT_REQUIRED, e o
    # requestState volta para o servidor no retry.
    # ----------------------------------------------------------------------

    async def _executar_pedido(self, task: Tarefa, texto: str) -> None:
        pedido = self._traduzir_pedido(task, texto)
        if pedido is None:
            return
        task.pedido = pedido
        try:
            resultado = await self.host.chamar_reservar_sala(pedido, task.traceparent)
        except MCPError as erro:
            task.estado = FALHOU
            task.responder(f"Erro de protocolo do servidor MCP: {erro}")
            LOGGER.warning("task=%s falhou com erro de protocolo MCP: %s", task.id, erro)
            return
        except Exception as erro:  # servidor MCP fora do ar, timeout etc.
            task.estado = FALHOU
            task.responder(f"Servidor MCP indisponivel: {erro}")
            LOGGER.warning("task=%s falhou: %r", task.id, erro)
            return
        self._aplicar_resultado(task, resultado, recusa_pode_cancelar=False)

    async def _retomar_task(self, task: Tarefa, texto: str) -> None:
        """Continuacao: `escolha=<id da sala>` ou `escolha=recusar`.

        A escolha e validada contra o enum que veio na elicitation (o campo
        NAO opaco): fora do enum a Task permanece em INPUT_REQUIRED e a lista
        de alternativas e repetida.
        """
        escolha = REGEX_DA_ESCOLHA.fullmatch(texto)
        if escolha is None:
            task.estado = AGUARDANDO_INPUT
            task.responder(f"alternativas: {', '.join(task.alternativas)}")
            return
        valor = escolha.group(1)

        if valor == "recusar":
            resposta = {"action": "decline"}
        elif valor in task.alternativas:
            resposta = {"action": "accept", "content": {"sala": valor}}
        else:
            # Escolha fora do enum: mantem a pausa e repete as alternativas.
            task.estado = AGUARDANDO_INPUT
            task.responder(f"alternativas: {', '.join(task.alternativas)}")
            return

        assert task.pedido is not None
        assert task.chave_de_elicitation is not None
        try:
            resultado = await self.host.chamar_reservar_sala(
                task.pedido,
                task.traceparent,
                input_responses={task.chave_de_elicitation: resposta},
                request_state=task.request_state,
            )
        except MCPError as erro:
            task.estado = FALHOU
            task.responder(f"Erro de protocolo do servidor MCP: {erro}")
            LOGGER.warning("task=%s falhou no retry com erro de protocolo MCP: %s", task.id, erro)
            return
        except Exception as erro:
            task.estado = FALHOU
            task.responder(f"Servidor MCP indisponivel: {erro}")
            LOGGER.warning("task=%s falhou no retry: %r", task.id, erro)
            return
        self._aplicar_resultado(task, resultado, recusa_pode_cancelar=True)

    def _traduzir_pedido(self, task: Tarefa, texto: str) -> dict[str, str] | None:
        pedido = REGEX_DO_PEDIDO.fullmatch(texto)
        if pedido is None:
            task.estado = FALHOU
            task.responder(
                "Pedido invalido. Formato esperado: "
                "reservar sala=<id> inicio=<iso8601> fim=<iso8601> responsavel=<nome>"
            )
            return None
        return {
            "sala": pedido.group(1),
            "inicio": pedido.group(2),
            "fim": pedido.group(3),
            "responsavel": pedido.group(4),
        }

    def _aplicar_resultado(self, task: Tarefa, resultado: Any, *, recusa_pode_cancelar: bool) -> None:
        """Traduz o resultado do tools/call para o estado da Task.

        - CallToolResult com isError: Task FAILED com a mensagem exata da tool.
        - CallToolResult com reserva: Task COMPLETED com o artifact.
        - CallToolResult sem reserva (recusa): Task CANCELED.
        - InputRequiredResult: Task INPUT_REQUIRED — o requestState fica
          guardado ligado a Task e nao e exposto em lugar nenhum.
        """
        if isinstance(resultado, InputRequiredResult):
            self._pausar(task, resultado)
            return
        if isinstance(resultado, CallToolResult):
            texto = " ".join(
                bloco.text for bloco in resultado.content if getattr(bloco, "text", None)
            )
            if resultado.is_error:
                task.estado = FALHOU
                task.responder(texto)
                return
            estruturado = resultado.structured_content or {}
            if estruturado.get("reservado"):
                self._concluir(task, estruturado)
            elif recusa_pode_cancelar:
                task.estado = CANCELADA
                task.responder("Reserva recusada pelo usuario: nenhuma sala reservada.")
            else:
                task.estado = FALHOU
                task.responder("O servidor MCP concluiu sem reservar a sala.")
            return
        task.estado = FALHOU
        task.responder(f"Resultado inesperado do servidor MCP: {resultado!r}")

    def _pausar(self, task: Tarefa, resultado: InputRequiredResult) -> None:
        """A pausa da Task: onde o input_required do MCP encontra o A2A."""
        if not resultado.input_requests:
            task.estado = FALHOU
            task.responder("O servidor MCP pediu input sem elicitation.")
            return
        chave, requisicao = next(iter(resultado.input_requests.items()))
        schema = requisicao.params.requested_schema
        campo = (schema.get("properties") or {}).get("sala", {})
        alternativas = campo.get("enum") or ([campo["const"]] if "const" in campo else [])
        if not alternativas:
            task.estado = FALHOU
            task.responder("A elicitation chegou sem alternativas.")
            return
        # O estado pausado e por Task: cada uma guarda o SEU requestState.
        task.request_state = resultado.request_state
        task.chave_de_elicitation = chave
        task.alternativas = list(alternativas)
        task.estado = AGUARDANDO_INPUT
        task.responder(f"alternativas: {', '.join(alternativas)}")

    def _concluir(self, task: Tarefa, estruturado: dict[str, Any]) -> None:
        """A conclusao: o produto da Task e o artifact da reserva."""
        versao_da_politica = self.host.versao_da_politica
        conteudo = json.dumps(
            {
                "reserva": estruturado.get("reserva"),
                "sala": estruturado.get("sala"),
                "inicio": estruturado.get("inicio"),
                "fim": estruturado.get("fim"),
                "responsavel": estruturado.get("responsavel"),
                "politica": versao_da_politica,
            }
        )
        task.artifacts.append(
            {
                "artifactId": f"art-{secrets.token_hex(6)}",
                "name": "reserva",
                "parts": [{"text": conteudo}],
            }
        )
        task.estado = CONCLUIDA
        task.responder(
            f"Reserva {estruturado.get('reserva')} confirmada na {estruturado.get('sala')}."
        )


# ---------------------------------------------------------------------------
# Bindings HTTP (JSON-RPC 2.0 sobre HTTP)
# ---------------------------------------------------------------------------


def montar_app(agente: Agente, card: dict[str, Any]) -> Starlette:
    async def endpoint_do_card(_request: Any) -> JSONResponse:
        return JSONResponse(card)

    async def endpoint_a2a(request: Any) -> JSONResponse:
        try:
            corpo = await request.json()
        except Exception:
            return JSONResponse(
                {
                    "jsonrpc": "2.0",
                    "id": None,
                    "error": {"code": -32700, "message": "Parse error"},
                },
                status_code=200,
            )
        if not isinstance(corpo, dict) or "jsonrpc" not in corpo:
            return JSONResponse(
                {
                    "jsonrpc": "2.0",
                    "id": None,
                    "error": {"code": -32600, "message": "Invalid Request"},
                }
            )
        metodo = corpo.get("method")
        identificador = corpo.get("id")
        params = corpo.get("params") or {}
        if not isinstance(params, dict):
            params = {}
        traceparent = request.headers.get("traceparent")

        try:
            if metodo == "SendMessage":
                resultado = {"task": await agente.receber_mensagem(params, traceparent)}
            elif metodo == "GetTask":
                resultado = {"task": agente.obter_task(params)}
            else:
                raise ErroA2A(-32601, f"Method not found: {metodo}")
        except ErroA2A as erro:
            LOGGER.info("a2a method=%s id=%s erro=%s", metodo, identificador, erro.message)
            return JSONResponse(
                {
                    "jsonrpc": "2.0",
                    "id": identificador,
                    "error": {"code": erro.code, "message": erro.message},
                }
            )
        LOGGER.info(
            "a2a method=%s id=%s traceparent=%s",
            metodo,
            identificador,
            traceparent or "-",
        )
        return JSONResponse({"jsonrpc": "2.0", "id": identificador, "result": resultado})

    @asynccontextmanager
    async def lifespan(_app: Any):
        yield
        await agente.host.stop()

    return Starlette(
        routes=[
            Route("/.well-known/agent-card.json", endpoint_do_card, methods=["GET"]),
            Route("/a2a", endpoint_a2a, methods=["POST"]),
        ],
        lifespan=lifespan,
    )


def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
        stream=sys.stderr,
    )
    porta = int(os.environ.get("AGENTE_PORT", "7300"))
    host = os.environ.get("AGENTE_HOST", "127.0.0.1")
    url_do_mcp = os.environ.get("MCP_URL", "http://127.0.0.1:7301/mcp")

    host_mcp = HostMCP(url_do_mcp)
    agente = Agente(host_mcp)
    card = montar_card(f"http://{host}:{porta}/a2a")
    app = montar_app(agente, card)

    print(
        f"agente A2A Central de Salas subindo em http://{host}:{porta}/a2a "
        f"(host MCP: {url_do_mcp})",
        file=sys.stderr,
    )
    uvicorn.run(app, host=host, port=porta, log_level="warning")


if __name__ == "__main__":
    main()
