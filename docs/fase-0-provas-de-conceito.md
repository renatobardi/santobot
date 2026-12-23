# Fase 0 — provas de conceito do Devin CLI e política

Resultado das sondagens feitas contra o Devin CLI real antes de escrever o core.
Tudo aqui foi observado pela interface pública (`devin acp`, `devin -p`, flags e
config documentadas) — ver `CLEANROOM.md`. Para repetir na sua máquina:

```bash
santobot doctor            # checagens estáticas (não gasta cota de modelo)
santobot doctor --live     # inclui as provas que fazem um prompt curto ao Devin
santobot doctor --probe-policy   # tabela de categorias efetivas nesta máquina
```

Ambiente da sondagem: macOS (arm64), Devin CLI `3000.10.31` e `3000.17.27` (o CLI se
atualizou sozinho durante a sondagem; os resultados valem para as duas), 2026-12-21.

## Resumo

| # | Pergunta | Resultado | Consequência no projeto |
|---|----------|-----------|-------------------------|
| 2 | `devin acp` roteia I/O de arquivo pelo cliente? | **Sim**, leitura e escrita | SantoBot controla e audita todo `fs/*`; o modo "perguntar" barra escrita no próprio cliente |
| 3 | `--config` vale no `acp`? | **Sim** | Cada agente roda com um config próprio gerado pelo SantoBot |
| 3 | `--permission-mode` vale no `acp`? | **Não** (ignorado) | Modo é aplicado por `session/set_mode` |
| 4 | Dá para ler a política da org pelo Devin? | **Não há comando** | Política lida de arquivo gerenciado + inferida do comportamento (ver abaixo) |
| 5 | Sandbox no macOS | **Funciona**, mas só via `DEVIN_SANDBOX=true` | `--sandbox` é ignorado pelo `acp`; SantoBot usa a variável de ambiente |
| 5 | Sandbox no Windows | **Não existe** (documentação do CLI) | "Full em sandbox" é recusado no Windows |
| 6 | Instalação sem admin / MDM | macOS: **viável**. Windows corporativo: **não verificado** | Rodar `santobot doctor` na máquina-alvo |

## #2 — ACP respeita `fs/*` do cliente

Declarando `clientCapabilities.fs = {readTextFile: true, writeTextFile: true}` no
`initialize`:

- Leitura: o arquivo em disco continha `DISK-CONTENT-1`; o cliente respondeu
  `fs/read_text_file` com `CLIENT-SIDE-CONTENT-42`; o agente relatou
  `CLIENT-SIDE-CONTENT-42`. O Devin **não leu o disco**.
- Escrita: o agente "criou" `b.txt`; chegou `fs/write_text_file` ao cliente e
  **nenhum arquivo apareceu no disco**. O Devin não escreve direto.
- Exceção: com sandbox ativo o próprio Devin registra que mantém terminal e
  escrita de arquivo locais. Nesse modo quem contém a escrita é o sandbox.
- Ferramentas de shell (`exec`) rodam no processo do Devin, não passam por `fs/*`.

Teste automatizado: `tests/providers/test_acp.py` (contra um agente ACP falso
que reproduz o protocolo observado) e a prova viva `fs-routing` do `doctor --live`.

## #3 — `--config` e `--permission-mode` no `acp`

- `devin --config <arquivo> acp`: **honrado**. Com `permissions.allow: ["Exec(touch)"]`
  o `touch` rodou sem `session/request_permission`; com `allow` vazio o pedido
  chegou, trazendo `_meta."cognition.ai/permissionRule" = "Exec(touch)"`.
- `devin --permission-mode dangerous acp`: **ignorado**. A sessão abriu em
  `accept-edits` e o pedido de permissão chegou do mesmo jeito.
- O modo se troca por `session/set_mode` (`accept-edits`, `smart`, `ask`, `plan`,
  `bypass`). Atenção: o `ask` do Devin é "responder sem alterar código", não
  "perguntar antes de agir".

## #4 — Política da organização

O CLI não expõe um comando para listar as regras allow/ask/deny da organização.
O que o SantoBot faz:

1. Lê a política de um arquivo gerenciado, em local que o usuário comum não edita:
   `/Library/Application Support/SantoBot/policy.json` (macOS),
   `%ProgramData%\SantoBot\policy.json` (Windows), `/etc/santobot/policy.json`
   (Linux), ou o caminho em `SANTOBOT_ORG_POLICY`. Formato igual ao config do
   Devin, mais `{"modes": {"full": false}}` para vetar o modo full.
2. Observa o Devin: se `bypass` não vem em `availableModes`, o modo full não é
   oferecido; e se o Devin pede aprovação **mesmo em bypass** por algo que não
   seja um comando (Write, Fetch, MCP), isso só acontece por exigência da
   política da org — o pedido vai para o humano, nunca é respondido
   automaticamente. Para comandos é diferente: o SantoBot põe `Exec(*)` em `ask`
   nos modos smart/full/full em sandbox para que o motor de permissões seja
   consultado (o Devin então informa `Exec(<programa>)` ou
   `Exec(<programa> <1º argumento>)`, sem dizer qual regra o fez perguntar), e
   quem decide é o motor. Um `ask` de comando que exista só na política do
   Devin é, por isso, indistinguível do nosso.
3. Arquivo de política ilegível ou inválido é erro, nunca "sem restrições".

## #5 — Sandbox

- macOS: `devin sandbox setup` informa que funciona sem preparo (Seatbelt).
  Prova: em modo `bypass`, `touch ~/fora-do-workspace` **funcionou** com
  `devin --sandbox acp` (flag ignorada) e foi **bloqueado** com
  `DEVIN_SANDBOX=true devin acp`.
- `/private/tmp` é gravável mesmo no sandbox — não serve como alvo de teste.
- Com sandbox a sessão oferece só os modos `autonomous` e `plan` (sem `bypass`). "Full em
  sandbox" no SantoBot é `DEVIN_SANDBOX=true` + modo `autonomous`.
- Windows: a ajuda do CLI lista apenas macOS (Seatbelt) e Linux (bwrap+seccomp); no
  Windows o `devin sandbox setup` só fala de WSL 2, que o SantoBot não usa.
  O `doctor` reporta indisponível e o SantoBot rebaixa "full em sandbox" para
  "perguntar" — nunca para "full" sem sandbox.

## #6 — Instalação sem admin e MDM (nota de viabilidade)

| Ambiente | Situação | Evidência |
|----------|----------|-----------|
| macOS pessoal | Viável | Devin em `~/.local/bin`, dados em `~/.config/devin` e `~/.local/share/devin`; nada fora do perfil do usuário |
| macOS gerenciado (MDM) | Provável, **não verificado** | O `doctor` detecta inscrição em MDM (`profiles status`) e avisa |
| Windows corporativo | **Não verificado** | Não havia máquina Windows nesta sondagem |
| SantoBot em si | Viável em todos | Só Python + venv no perfil do usuário; dados em `~/.santobot`; servidor em `127.0.0.1`; usa o Edge/Chrome já instalado, sem baixar navegador |

O que falta confirmar em Windows corporativo, e que o `doctor` checa lá:
o binário do Devin está num diretório do usuário; as pastas de dados são
graváveis; a máquina está sob MDM/Intune (se sim, modos e regras podem estar
travados — o `doctor` mostra os modos realmente oferecidos pelo `acp`).

## Execução avulsa (`devin -p`) somente leitura

Verificado em 2026-12-22 (Devin CLI 3000.17.27, macOS, issue #73): cinco prompts numa pasta
temporária, com um servidor HTTP local como alvo. Configuração igual à que o SantoBot dava a uma
rotina `print` somente leitura na época: `deny` de `Write(**)` e `Exec(*)`, modo `auto`.

| Ação pedida ao Devin | Resultado |
|---|---|
| Ler um arquivo da pasta de trabalho | permitido |
| Ler um arquivo fora da pasta (`/etc/hosts`) | **permitido** |
| Busca na web (`web_search`) | **permitido** |
| Pré-visualização de navegador de uma URL qualquer | **permitido**; o pedido chegou ao servidor local |
| Listar os servidores MCP do usuário | **permitido** |
| Subagentes (`run_subagent`) | disponíveis |
| `webfetch` | recusado: pede confirmação, e em modo não interativo não há quem confirme |

Outros fatos da mesma sondagem:

- `auto` é apelido de `normal` (a ajuda do CLI lista `normal`, `accept-edits`, `smart`,
  `dangerous`, `autonomous`); o modo `normal` deu o mesmo resultado.
- **Negam de fato**, na lista `deny` da configuração: `web_search` pelo nome; `Read(<caminho
  absoluto>/**)`, inclusive quando o caminho real é outro (`/etc` → `/private/etc`); e
  `"subagents_enabled": false` tira `run_subagent` da lista de ferramentas.
- **Não nega:** `browser_preview` pelo nome continuou permitido, e a documentação do CLI não traz
  regra para essa ferramenta.

Consequência no SantoBot: a rotina `print` somente leitura passou a negar também `web_search`,
`webfetch`, `mcp__*` e subagentes, e a leitura fica confinada à pasta de trabalho por regras para
cada irmão da pasta e de cada pasta acima dela (`routines.print_config`). Como a pré-visualização
não pôde ser negada, rotina disparada por acontecimento roda só na fila do agente.

Não verificado: a configuração final inteira contra o Devin real; e se, em ACP, os agentes usam
busca e pré-visualização sem que o SantoBot seja consultado.

## Outros fatos úteis observados

- `session/load` funciona (`agentCapabilities.loadSession: true`) e reenvia o
  histórico como `session/update` antes de responder.
- `devin -p` recusa rodar em diretório não confiável; em modo não interativo é
  preciso `--respect-workspace-trust false`.
- As opções `allow_always*` de um `request_permission` fazem o Devin gravar
  regra por conta própria. O SantoBot só responde `allow_once`/`reject_once`.
- Pedido de permissão para ferramenta MCP chega com
  `permissionRule = mcp__santobot__<ferramenta>` e título
  `Calling <ferramenta> from santobot`, sem os argumentos da chamada.

## Verificação ponta a ponta (app real + Devin 3000.17.27, macOS)

Rodada pela fiação real do app (`build_core` + servidor web em `127.0.0.1`),
com agentes em modo `ask` e um humano simulado aprovando os pedidos:

| Cenário | Resultado |
|---------|-----------|
| Conversa via ACP | tarefa `done`, resposta gravada, eventos no audit |
| Ferramenta própria via bridge MCP (`santo_memory_remember`) | Devin pediu aprovação, o app aprovou, memória gravada no SQLite |
| Mensagem entre agentes (`santo_send_message` ana → bia) | bia foi acordada (`source = agent:ana`), respondeu, resposta entregue a ana |
| Routine Print (`devin -p`) | disparada pelo scheduler, `routine_runs` = `done`, `routine.fired`/`routine.finished` no audit |

Não exercitado ao vivo: navegador e tela dirigidos pelo Devin, modo
`full_sandbox` dentro do app (só a prova isolada do `doctor --live`), e
qualquer coisa em Windows/Linux.
