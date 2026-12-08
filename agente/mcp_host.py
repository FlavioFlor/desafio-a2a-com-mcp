"""O agente como host MCP: descobre as tools, le a politica e dirige o MRTR.

O agente nao carrega lista fixa de tools: descobre por tools/list em runtime,
antes da primeira chamada. Todo request MCP sai com o envelope `_meta`
obrigatorio (protocolVersion, clientInfo, clientCapabilities com elicitation
em form mode) e com o traceparent propagado do cliente A2A, alem dos headers
que o transporte espelha do corpo (MCP-Protocol-Version, Mcp-Method, Mcp-Name).

O MRTR e dirigido a mao: `call_tool(..., allow_input_required=True)` devolve o
`InputRequiredResult` cru, sem responder a elicitation sozinho — sem isso a
Task do A2A nunca pausaria. O requestState e tratado como opaco: guardado,
ecoado sem modificacao, nunca aberto nem interpretado.
"""

from __future__ import annotations

import asyncio
import secrets
from contextlib import AsyncExitStack
from typing import Any

from mcp import Client, Implementation
from mcp.types import PaginatedRequestParams


def traceparent_com_span_novo(traceparent: str) -> str:
    """Mantem o trace-id, renova o span-id (W3C trace context)."""
    partes = traceparent.split("-")
    if len(partes) == 4:
        return f"00-{partes[1]}-{secrets.token_hex(8)}-01"
    return traceparent


def novo_traceparent() -> str:
    return f"00-{secrets.token_hex(16)}-{secrets.token_hex(8)}-01"


async def _tripwire_de_elicitation(context: Any, params: Any) -> Any:
    """Nunca responde elicitation pelo agente.

    Se este callback disparar, e bug: a resposta ao servidor MCP so pode
    existir depois de o cliente A2A retomar a Task com `escolha=...`.
    """
    raise RuntimeError("o agente nao responde elicitation sozinho: a Task deve pausar")


class HostMCP:
    """Host MCP por dentro do agente, falando HTTP com o servidor de salas.

    Mantem um objeto cliente vivo entre chamadas (normal e recomendado); o
    estado de protocolo, por ser stateless, viaja por request no `_meta`, nao
    na conexao.
    """

    def __init__(self, url: str) -> None:
        self.url = url
        self._stack: AsyncExitStack | None = None
        self._client: Client | None = None
        self._lock = asyncio.Lock()
        self._descoberto = False
        self.versao_da_politica: str | None = None

    async def stop(self) -> None:
        if self._stack is not None:
            await self._stack.aclose()
        self._stack = None
        self._client = None
        self._descoberto = False

    async def _garantir(self, traceparent: str) -> Client:
        """Conecta (uma vez) e descobre tools e politica (uma vez)."""
        async with self._lock:
            if self._client is None:
                stack = AsyncExitStack()
                client = await stack.enter_async_context(
                    Client(
                        self.url,
                        mode="2026-07-28",
                        client_info=Implementation(name="agente-central-de-salas", version="1.0.0"),
                        elicitation_callback=_tripwire_de_elicitation,
                        cache=None,
                    )
                )
                self._stack = stack
                self._client = client
            if not self._descoberto:
                # Descoberta em runtime contra schema hardcoded: tools/list
                # acontece antes de qualquer tools/call.
                await self._client.session.list_tools(
                    params=PaginatedRequestParams(_meta={"traceparent": traceparent_com_span_novo(traceparent)})
                )
                # A versao da politica sai do resource, nao do codigo.
                resultado = await self._client.session.read_resource(
                    "politica://uso",
                    meta={"traceparent": traceparent_com_span_novo(traceparent)},
                )
                texto = resultado.contents[0].text
                self.versao_da_politica = texto.splitlines()[0].split(":", 1)[1].strip()
                self._descoberto = True
            return self._client

    async def chamar_reservar_sala(
        self,
        pedido: dict[str, str],
        traceparent: str,
        *,
        input_responses: dict[str, Any] | None = None,
        request_state: str | None = None,
    ) -> Any:
        """Chama reservar_sala e devolve o resultado cru.

        O resultado pode ser um CallToolResult (complete, com ou sem isError)
        ou um InputRequiredResult (o servidor pediu input). O retry usa os
        argumentos ORIGINAIS guardados com a Task, o requestState ecoado sem
        modificacao e um id de JSON-RPC novo (cada request do SDK ja tem id
        proprio).
        """
        client = await self._garantir(traceparent)
        return await client.session.call_tool(
            "reservar_sala",
            arguments={
                "sala": pedido["sala"],
                "inicio": pedido["inicio"],
                "fim": pedido["fim"],
                "responsavel": pedido["responsavel"],
            },
            input_responses=input_responses,
            request_state=request_state,
            meta={"traceparent": traceparent_com_span_novo(traceparent)},
            allow_input_required=True,
        )
