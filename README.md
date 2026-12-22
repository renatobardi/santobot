# santobot

SantoBot — workspace local de agentes em Python, orquestrando o Devin CLI (clean-room).

Um app local, de um usuário só: você cria agentes, cada um com seu workspace, modo de permissão e
memória; conversa com eles, agenda routines, deixa que troquem mensagens e delega tarefas — tudo
auditado em SQLite, com aprovação humana onde a política pede.

> Estado: primeira implementação completa das fases 0–6 (issues #1–#32). Validado em macOS com o
> Devin CLI real. Windows e Linux passam em tipos e testes unitários, mas **não foram exercitados em
> máquina real** — veja [Limitações](#limitações-conhecidas).

## Instalação

Requer Python 3.11+ e o [Devin CLI](https://devin.ai) instalado e autenticado (`devin`).

```bash
uv venv && uv pip install -e '.[browser,computer]'
```

Extras: `browser` (Playwright, usa o Edge/Chrome já instalado — não baixa navegador), `computer`
(controle de tela: pyobjc no macOS, pywinauto no Windows), `dev` (pytest, ruff, mypy, pip-licenses).

## Uso

```bash
santobot doctor
```

Verifica o ambiente (Devin instalado, roteamento de arquivos, sandbox, política da organização).
`--live` roda as provas contra o Devin real (gasta poucos prompts); `--probe-policy` mostra as
categorias de permissão efetivas sob a política da organização.

```bash
santobot serve --open
```

Sobe o servidor em `127.0.0.1` numa porta aleatória e imprime um link de uso único. O painel só
aceita a sessão criada por esse link.

No painel: agentes (chat ao vivo, fila, permissões, memória), aprovações, routines, canais e
tarefas delegadas, auditoria e o doctor.

Dados ficam em `~/.santobot` (ou `SANTOBOT_HOME`): `santobot.db`, perfis de navegador, capturas de
tela e a configuração do Devin de cada agente.

## Arquitetura

```
UI (Jinja2 + HTMX + SSE)  ─┐
CLI (serve, doctor)        ├─ Core ─ Supervisor ─ AgentRuntime ─ AcpProvider ── devin acp
MCP bridge (stdio → HTTP) ─┘    │        │            │           PrintProvider ─ devin -p
                                 │        │            └─ PolicyGate ─ motor de permissões ─ aprovações
                                 │        └─ TaskQueue (SQLite; 1 tarefa em execução por agente)
                                 └─ Messaging · Routines/Scheduler · Memory · Browser · Computer · Audit
```

- **SQLite é a fonte da verdade** (`src/santobot/db/migrations`). O estado em memória é só cache.
- **Provider** (`providers/`): `devin acp` (JSON-RPC por stdio) para conversas; `devin -p` para
  routines sem interação. Implementação clean-room — veja [CLEANROOM.md](CLEANROOM.md).
- **Ferramentas próprias** (`santo_*`) chegam ao Devin por um servidor MCP mínimo
  (`santobot.mcp_bridge`) que repassa ao app por HTTP local, autenticado por token por agente.
- **Fase 0**: o que foi verificado sobre o Devin CLI está em
  [docs/fase-0-provas-de-conceito.md](docs/fase-0-provas-de-conceito.md).

## Permissões

Modos por agente:

| Modo | O que faz sem perguntar |
|---|---|
| `ask` | só as categorias marcadas (padrão: ler o workspace e ferramentas `santo_*` de leitura) |
| `accept_edits` | + editar arquivos do workspace |
| `smart` | + o que o Devin julgar seguro |
| `full_sandbox` | tudo **dentro** do sandbox do Devin (Exec, MCP e arquivos do workspace); App, Browser e caminhos de fora continuam pedindo aprovação |
| `full` | tudo, exceto o que a organização ou o agente negam ou mandam perguntar |

Precedência: deny da org > deny do agente > ask da org > ask do agente > modo > allow do agente /
categorias > allow da org > perguntar.

Regras usam a sintaxe do Devin (`Exec(git status)`, `Read(docs/**)`, `Write(**)`,
`Fetch(domain:example.com)`, `Mcp(...)`) mais duas do SantoBot: `Browser(domain:…)` e
`App(<bundle id no macOS | nome do .exe no Windows>)`.

Política da organização: arquivo JSON no formato da config do Devin, mais `{"modes": {"full": false}}`
para proibir modos. Lido de `SANTOBOT_ORG_POLICY`, `/Library/Application Support/SantoBot/policy.json`,
`%ProgramData%\SantoBot\policy.json` ou `/etc/santobot/policy.json`. **Arquivo ilegível bloqueia
tudo** (falha fechada).

## Desenvolvimento

```bash
uv pip install -e '.[dev,browser,computer]'
```

```bash
.venv/bin/python -m pytest -q && .venv/bin/ruff check src tests && .venv/bin/mypy src/santobot
```

A checagem de licenças roda no CI sobre as dependências distribuídas (sem as de dev):
`pip-licenses -s --from=mixed --format=json > licenses.json` e
`python scripts/check_licenses.py licenses.json --ignore santobot`.

Só entram dependências MIT/BSD/Apache/PSF (por isso não há `pyautogui`, `httpx`, SDK do MCP nem
`croniter` — o equivalente é escrito aqui). Testes com Chrome real, headless:
`SANTOBOT_BROWSER_TESTS=1 pytest tests/browser`.

## Limitações conhecidas

Não verificado:

- **Windows e Linux em máquina real** (inclusive Edge, pywinauto e o sandbox fora do macOS). O CI
  (`.github/workflows/ci.yml`) cobre os três, mas ainda não rodou no GitHub.
- **Eventos reais de mouse/teclado** e a leitura da janela sob o ponteiro no macOS: testados só com
  backends falsos. Exigem permissão de Acessibilidade e Gravação de Tela.
- A **tabela de política da organização do Devin** não é exposta pelo CLI; o SantoBot aplica só o
  arquivo de política próprio e o que o Devin recusar em tempo de execução.

Segurança — riscos residuais aceitos nesta versão:

- **Injeção de prompt entre agentes**: um agente só acorda outro de privilégio igual ou menor, com
  teto de 20 turnos por origem, mas o conteúdo de uma mensagem ainda pode influenciar quem a lê.
- **Navegador**: o escopo vale para navegação e sub-recursos HTTP; WebSockets e nomes DNS que
  resolvem para 127.0.0.1 não são interceptados.
- **Tela**: o escopo é o app em primeiro plano e a janela sob o clique; atalhos de sistema são
  recusados. Não há isolamento real — use `App(...)` com parcimônia.
- **Token da bridge** fica no ambiente do processo MCP: outro processo do mesmo usuário pode lê-lo.
  Ele é trocado a cada início, revogado ao parar e só vale enquanto o agente tem tarefa em execução.
- **Regras de shell** são análise de texto: expansão de chaves (`{a,b}`), escapes `$'\x..'` e
  recursão sem argumento de caminho podem escapar de um deny de `Read`. Para segredos, prefira
  `full_sandbox` ou não dar `Exec` amplo.
- **Redação** é heurística: cobre os formatos comuns de chave/token, não todos.
- Corrida de symlink (TOCTOU) entre a decisão e a escrita não é fechada.
- Em modo `full` com deny de `Read(**/…)` da organização, comandos como `cd src && pytest` passam a
  pedir aprovação (conservador de propósito).
