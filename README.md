# A Ponte: um agente A2A com MCP por dentro

Entrega do desafio **A Ponte** — um servidor MCP que expõe as capacidades do
domínio (salas de reunião da Hill Valley Tech) e um agente que consome esse
servidor por dentro (como host MCP) e se oferece ao mundo por fora (como
servidor A2A).

```
cliente A2A ──JSON-RPC/HTTP──> agente (7300) ──Streamable HTTP/MCP──> servidor MCP (7301)
   ^                                   |                                      |
   |                                   |  tools/list, resources/read,        |  tools, resource,
   |  SendMessage / GetTask            |  tools/call (com _meta por request) |  MRTR (input_required
   |  Task pausada em                  |                                      |  -> requestState -> retry)
   +-- TASK_STATE_INPUT_REQUIRED <-----+                                      |
        (o requestState fica guardado na Task, invisível para o cliente)      |
```

## Stack

- **SDK oficial do MCP v2** (Python, `mcp==2.3.0`, revisão `2026-07-28` da spec) para o servidor
  e para o cliente do agente — os dois lados falam HTTP de verdade, cada um no seu processo.
- **A2A v1.0** implementado com binding JSON-RPC 2.0 sobre HTTP (Starlette + uvicorn), sem LLM
  em nenhum ponto do caminho de execução: dado o mesmo pedido, o resultado é sempre o mesmo.
- Versões travadas nos `pyproject.toml` de cada processo.
- Portas: agente em `7300` (`/a2a` e `/.well-known/agent-card.json`), servidor MCP em `7301`
  (`/mcp`). Parametrizáveis por `AGENTE_PORT`, `MCP_PORT`, `MCP_URL` (defaults são esses).

## Como rodar

Requisitos: Python 3.10 ou superior. Os três passos abaixo partem de um clone
limpo deste repositório, cada um em um terminal próprio.

**1. Gere a chave de integridade do `requestState`**

O servidor MCP recusa subir sem ela. A chave nunca é versionada — o repositório
é público:

```bash
python -c "import secrets; print(secrets.token_hex(32))"
```

**2. Suba o servidor MCP** (terminal 1 — mantenha-o visível: o stderr dele é o
instrumento de depuração do desafio)

Linux/macOS:

```bash
cd servidor-mcp
python -m venv .venv
.venv/bin/pip install .
export REQUEST_STATE_SECRET=<a chave gerada acima>
.venv/bin/python servidor.py
```

Windows (PowerShell):

```powershell
cd servidor-mcp
python -m venv .venv
.venv\Scripts\pip install .
$env:REQUEST_STATE_SECRET = "<a chave gerada acima>"
.venv\Scripts\python servidor.py
```

**3. Suba o agente** (terminal 2)

Linux/macOS:

```bash
cd agente
python -m venv .venv
.venv/bin/pip install .
.venv/bin/python agente.py
```

Windows (PowerShell):

```powershell
cd agente
python -m venv .venv
.venv\Scripts\pip install .
.venv\Scripts\python agente.py
```

**4. Rode o validador** (terminal 3, a partir da raiz, com os dois processos
recém-iniciados):

```bash
python validador/validar.py --agente http://localhost:7300 --mcp http://localhost:7301
```

Para encerrar os processos, `Ctrl+C` em cada terminal. As reservas são mantidas
em memória e não sobrevivem a um restart — a exceção é o `requestState`, que
continua válido (o estado viaja nele, selado, e não no servidor).

## Onde a ponte acontece

A costura entre os dois mecanismos de estado — o `input_required` do MCP
(MRTR) e a Task do A2A — mora em dois pontos do código do agente:

1. **`_pausar` e `_aplicar_resultado` em `agente/agente.py`** — quando o
   `tools/call` retorna um `InputRequiredResult`, o agente coloca a Task em
   `TASK_STATE_INPUT_REQUIRED`, devolve como mensagem de texto exatamente a
   linha `alternativas: <ids>` (na ordem do `enum` da elicitation) e guarda o
   `requestState` e a chave do `inputRequests` ligados àquela Task — opacos,
   nunca abertos, nunca expostos em nenhuma resposta A2A.

2. **`_retomar_task` em `agente/agente.py`** — quando o cliente A2A responde
   com `escolha=<id>` (ou `escolha=recusar`) referenciando a mesma Task, o
   agente repete o `tools/call` **original** — mesmos argumentos, id de
   JSON-RPC novo — levando `inputResponses` com a mesma chave que veio no
   `inputRequests` e o `requestState` ecoado sem modificação. É aí que o
   `requestState` volta para o servidor MCP e o ciclo de MRTR fecha.

Do lado do servidor, o outro lado da costura: `reservar_sala` em
`servidor-mcp/servidor.py` devolve o `InputRequiredResult` com o pedido selado
no `requestState` (`_input_required`), e `_concluir_apos_resposta` reconstrói
o pedido a partir do próprio `requestState` quando o retry chega.

## Decisões técnicas

**Proteção do `requestState`.** O `requestState` é selado pelo
`RequestStateBoundary` do SDK (`mcp.server.request_state`): AES-256-GCM sob
chave derivada com HKDF-SHA256 — integridade *e* confidencialidade, então o
token é opaco de verdade, não um base64 legível. A boundary também carrega as
claims de expiração e de vinculação ao request: **vale 10 minutos** (600 s,
dentro da faixa de 5 a 30 minutos do enunciado) e é aceito apenas para o mesmo
`(method, tool, digest dos argumentos)` — argumentos adulterados no retry são
rejeitados com `-32602` antes de qualquer efeito. A chave vem da variável de
ambiente `REQUEST_STATE_SECRET` (mínimo de 32 bytes; o servidor recusa subir
sem ela), o que faz o retry funcionar mesmo depois de o processo do servidor
ser reiniciado. O conteúdo selado é o pedido original (sala, início, fim,
responsável) e as alternativas oferecidas — o servidor não guarda nada em
memória entre o `input_required` e o retry, e o retry conclui com os valores
selados.

**MRTR dirigido à mão, sem callback.** O agente chama
`client.session.call_tool(..., allow_input_required=True)`, que devolve o
`InputRequiredResult` cru. O `elicitation_callback` do cliente é um tripwire
que sempre levanta exceção: se a pergunta fosse respondida ali dentro, o ciclo
fecharia sem a Task do A2A pausar — metade do desafio evaporaria.

**Capability de elicitation em form mode.** Declarada pelo agente em
`io.modelcontextprotocol/clientCapabilities` do `_meta` de todo request (o
callback registrado faz o SDK anunciá-la). Do lado do servidor, o pedido que
vai elicitar sem a capability declarada recebe `-32021` com
`data.requiredCapabilities` e HTTP 400, sem nunca iniciar um request ao
cliente — o transporte stateless não tem canal de volta, e o servidor só
termina a resposta pedindo informação.

**Estado das Tasks.** Em memória, num dicionário do processo do agente, chaveado
por `taskId`: id, contextId, histórico, artifacts, e o estado da ponte
(`requestState`, chave da elicitação, alternativas e o pedido original para o
retry). Estados terminais são definitivos: `SendMessage` em Task `COMPLETED`,
`CANCELED` ou `FAILED` é recusado com erro. Nada de Task sobrevive a um restart
do agente — como as Tasks A2A só precisam durar enquanto o cliente conversa, e
cada reserva concluída já produziu seu efeito no servidor MCP, nada foi
persistido em disco.

**Erros de execução vs. de protocolo.** As validações de domínio (sala
inexistente, janela, duração, intervalo, sem alternativas) viram `isError: true`
com as mensagens exatas do enunciado (o SDK prefixa `Error executing tool ...`,
o que o enunciado aceita). Rejeições de envelope/protocolo (`-32602` sem
`_meta` obrigatório, `-32021` sem capability, `-32020` com header espelhado
divergente do corpo, `-32602` para `requestState` inválido) são geradas pela
escada de classificação do próprio SDK sobre o Streamable HTTP stateless
(2026-07-28): um POST, um JSON-RPC, sem `initialize` e sem `Mcp-Session-Id`.

**Trace.** O `traceparent` enviado pelo cliente A2A no header HTTP é propagado
para o `_meta` de todos os requests MCP daquela Task — mesmo trace-id, span-id
novo por request. Cada request recebido é registrado no stderr do servidor MCP
pelo middleware ASGI `LogDeRequests` (`servidor-mcp/servidor.py`), com método,
id do JSON-RPC e traceparent, antes mesmo da escada de classificação — inclusive
para requests que serão recusados.

**Determinismo.** Sem LLM, sem callback de elicitation, sem estado de protocolo
por sessão. O pedido é um formato fixo (`reservar sala=<id> inicio=<iso8601>
fim=<iso8601> responsavel=<nome>`) e a resposta à pausa também (`escolha=<id>`
ou `escolha=recusar`). A única dependência do `package`/`pyproject` além do
SDK MCP e do uvicorn/starlette é nenhuma.

## Saída do validador

Última execução, com os dois processos recém-iniciados (o `REQUEST_STATE_SECRET`
de cada execução é gerado na hora e não é o mesmo entre execuções — os tokens
de `requestState` não sobrevivem à troca da chave, por construção):

```
trace-id desta execucao: 104563622d4618a5974635a949f96083
procure esse valor no stderr do servidor MCP para conferir a propagacao do traceparent.

PASS 01 tools/list traz as tres tools
PASS 02 toda tool tem inputSchema de objeto
PASS 03 listar_salas devolve structuredContent e o mesmo JSON em texto
PASS 04 _meta sem protocolVersion devolve -32602 e HTTP 400
PASS 05 _meta sem clientCapabilities devolve -32602 e HTTP 400
PASS 06 tool inexistente e recusada, por -32602 ou por isError
PASS 07 resources/read de politica://uso devolve a politica
PASS 08 resources/read de URI inexistente devolve -32602
PASS 09 sala inexistente devolve isError com a mensagem exata
PASS 10 fora da janela devolve isError com a mensagem exata
PASS 11 duracao acima de 2h devolve isError com a mensagem exata
PASS 12 intervalo invertido devolve isError com a mensagem exata
PASS 13 conflito devolve input_required com inputRequests e requestState
PASS 14 a elicitation e form mode e oferece as alternativas na ordem certa
PASS 15 conflito sem a capability elicitation devolve -32021 e HTTP 400
PASS 16 retry com inputResponses e requestState conclui a reserva
PASS 17 requestState adulterado e rejeitado com -32602
PASS 18 argumentos adulterados no retry nao tomam efeito
PASS 19 recusa conclui sem reservar e sem isError
PASS 20 conflito sem alternativa possivel devolve isError com a mensagem exata

PASS 21 agent card responde 200 no well-known com JSON
PASS 22 o card declara a interface JSON-RPC com url e versao 1.0
PASS 23 o card declara a skill reservar-sala
PASS 24 SendMessage com sala livre conclui a Task
PASS 25 o artifact chama reserva e traz a versao da politica
PASS 26 GetTask devolve id, contextId e estado corrente
PASS 27 SendMessage com sala ocupada pausa a Task
PASS 28 a Task pausada lista as alternativas na ordem certa
PASS 29 escolha fora do enum mantem a Task pausada
PASS 30 a continuacao conclui a Task na sala escolhida
PASS 31 SendMessage em Task terminal e recusado
PASS 32 a recusa termina a Task em CANCELED
PASS 33 duas Tasks pausadas ao mesmo tempo concluem cada uma com a sua reserva
PASS 34 nenhuma resposta A2A carrega o requestState
PASS 35 sala inexistente termina a Task em FAILED com a mensagem da tool
PASS 36 o agente e deterministico: o mesmo pedido produz a mesma pausa

resumo: 36 passaram, 0 falharam, de 36 verificacoes
```

No stderr do servidor MCP dessa mesma execução, o `traceparent` com o trace-id
impresso pelo validador aparece no `tools/list` e no `resources/read` da
descoberta e em todos os `tools/call` das Tasks (com span-id novo em cada um) —
e o par de `tools/call` de cada reserva pausada mostra ids de JSON-RPC
diferentes entre o request inicial e o retry:

```
INFO mcp.request method=tools/call id=b98fdda0ca91 traceparent=00-104563622d4618a5974635a949f96083-66aa0d92ad801171-01
INFO mcp.request method=tools/list id=1 traceparent=00-104563622d4618a5974635a949f96083-29389d24a4b5060b-01
INFO mcp.request method=resources/read id=2 traceparent=00-104563622d4618a5974635a949f96083-186681ddcc241b6c-01
INFO mcp.request method=tools/call id=3 traceparent=00-104563622d4618a5974635a949f96083-c22fbff278ad111c-01
INFO mcp.request method=tools/call id=4 traceparent=00-104563622d4618a5974635a949f96083-03fb603abf5a263b-01
INFO mcp.request method=tools/call id=5 traceparent=00-104563622d4618a5974635a949f96083-43d574d0b6326aff-01
```

O retry após restart do servidor MCP (passo 12 do fluxo do avaliador) também
foi verificado: um `requestState` selado antes do restart conclui a reserva
depois dele, porque o pedido viaja selado no token e a chave vem de
`REQUEST_STATE_SECRET`.
