# santobot

SantoBot — workspace local de agentes em Python, orquestrando o Devin CLI (clean-room).

Um app local, de um usuário só: você cria agentes, cada um com seu workspace, modo de permissão e
memória; conversa com eles, agenda rotinas, deixa que troquem mensagens e delega tarefas — tudo
auditado em SQLite, com aprovação humana onde a política pede.

> Estado: primeira implementação completa das fases 0–6 (issues #1–#32). Validado em macOS com o
> Devin CLI real. Linux passa em tipos e testes no CI, mas **nunca rodou com o Devin de verdade**.
> **Windows passa em tipos e testes no CI, mas nunca rodou em máquina real com o Devin**
> ([#43](https://github.com/renatobardi/santobot/issues/43)) — veja [Limitações](#limitações-conhecidas).

## Instalação

Requer Python 3.11+ e o [Devin CLI](https://devin.ai) instalado e autenticado (`devin`).

```bash
uv venv && uv pip install -e '.[browser,computer]'
```

Extras: `browser` (Playwright, usa o Edge/Chrome já instalado — não baixa navegador), `computer`
(controle de tela: pyobjc no macOS, pywinauto no Windows, libX11/libXtst do sistema no Linux),
`dev` (pytest, ruff, mypy, pip-licenses).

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

Sobe o servidor em `127.0.0.1`, numa porta sorteada, e imprime um link de uso único. O painel só
aceita a sessão criada por esse link (precisa de JavaScript; se o navegador perder o armazenamento
local, reinicie o `serve` para obter outro link). Depois que um agente usa mouse ou teclado, o
painel recusa por 5 s tudo que amplia poderes (aprovar, subir modo, criar regra allow) e também
desligar o aviso de aprovações; pausar, cancelar, rejeitar e desligar os outros avisos funcionam
sempre.

A porta é sorteada a cada `serve`. `--port <n>` (1024 a 65535) escolhe uma, para quem precisa de um
endereço estável, por exemplo num webhook. Se ela estiver ocupada, o `serve` falha e diz qual é —
nunca troca de porta sozinho.

Só fixe a porta se precisar: ela passa a ser previsível para os outros programas desta máquina. Um
deles pode ocupá-la enquanto o SantoBot está fechado e, se o seu navegador abrir uma página dele
naquele endereço, deixar lá um *service worker* que intercepta o próximo link de uso único e toma o
painel. As outras defesas continuam valendo (token da rotina no webhook, conferência do servidor
pela linha de comando), mas não cobrem esse caso.

No painel: agentes (chat ao vivo, fila, permissões, memória), aprovações, rotinas, canais e
tarefas delegadas, auditoria e o doctor.

O título da aba conta as aprovações pendentes. Em Aprovações, "Ativar avisos" liga notificações do
navegador (aprovação pendente, pedido seu concluído ou com falha, rotina que falhou), escolhidas por
tipo e só com o nome do agente no texto.

Dados ficam em `~/.santobot` (ou `SANTOBOT_HOME`): `santobot.db`, perfis de navegador, capturas de
tela e a configuração do Devin de cada agente.

As capturas (`santo_browser_screenshot` e `santo_screen_capture`) vão como imagem para o agente, e
portanto para o modelo; a auditoria guarda só caminho, tamanho e SHA-256. Imagem não passa pela
redação: uma captura pode mostrar segredos que estejam na tela. A de `santo_screen_capture` mostra só
o app aprovado (o resto fica preto); o que estiver visível nele vai junto.

**Perguntar sobre a tela** (no painel do agente, extra `computer`): o clique captura o monitor
principal (no Linux, a tela X inteira: **todos os monitores**, não só o principal), você marca uma área, confere o recorte e escreve a pergunta.
**Capturar em 5 segundos** dá tempo de trazer outra janela para a frente: a página conta (e mostra
no título da aba), dá para cancelar, e fechar a página desiste; o período de silêncio vale no clique
e de novo na hora da captura.
A tela inteira fica só na memória, por até 2 minutos; guarda-se apenas o recorte (PNG na pasta do
agente, os últimos 20), e a auditoria registra tamanho e SHA-256. Não passa por aprovação, porque é
ação sua, e nenhum agente tem ferramenta para isso. A captura é a da tela como está naquele
instante; sem a contagem, a janela do navegador aparece nela. O modelo precisa receber imagens. A captura real em cada sistema não é coberta
por teste automático.

**Abas.** Cada agente tem até 8 abas só dele (`santo_browser_tabs`, `_tab_open`, `_tab_select`,
`_tab_close`); as outras ferramentas agem na selecionada, e cada aba tem as mesmas proteções. Um
pop-up para endereço aprovado vira aba: a janela do site não carrega nada, o endereço é reaberto
(sem `window.opener`, sem `Referer` e sem cookies `SameSite=Strict`; login por pop-up não funciona).
Isso exige um gesto (seu ou de um clique ou tecla do agente) num documento aprovado: o bloqueador de
pop-ups do Chrome fica ligado. Para outro endereço, ou sem gesto, é barrado e auditado, sem pedir
aprovação (sem gesto e vindo de quadro de outro processo, nem chega a existir e não é registrado);
pop-up sem endereço ou que envia formulário é fechado. Abas nascem atrás das outras; só
`_tab_select` e `_tab_open` trazem uma para a frente, e não quando pode haver senha preenchida em
outra (quadros de sites não aprovados não são examinados: uma senha digitada dentro de um deles não
conta). A janela que o próprio site abre com um gesto aparece por um instante antes de ser fechada.
Senha preenchida lacra só a própria aba, mas com ela nenhuma aba é fechada (salvo uma travada que
não seja a dela).

**Vários passos numa chamada.** `santo_browser_batch` executa de 1 a 20 das outras ferramentas
`santo_browser_*`, em ordem. Cada passo entra pela mesma porta de uma chamada isolada: mesmas
permissões, aprovações, limites e um par de eventos na auditoria (com a posição no lote). Para no
primeiro passo que falha ou é recusado; também antes do próximo passo se as permissões mudarem, o
agente for pausado, o pedido for cancelado, a ponte desistir
de esperar a resposta, o navegador for fechado ou o lote passar de 120 s de
trabalho (espera por aprovação não conta). Para também quando a página leva a outro site: nenhum
passo age num site diferente daquele em que o anterior terminou, e só `open`, `tab_open` e
`tab_select` podem trocar de site e deixar o lote seguir. Enquanto roda, outras chamadas ao navegador do mesmo
agente são recusadas. A resposta traz o desfecho de cada passo e um retrato final da aba
selecionada; no máximo 2 imagens vão anexadas.

**Diálogos do site.** `alert`, `confirm`, `prompt` e "sair da página?" não travam nem são
respondidos sozinhos: a ação que abriu um volta com o tipo e o texto, e o agente responde com
`santo_browser_dialog`, citando o id dele (resposta atrasada não cai no diálogo seguinte). Enquanto está aberto, nada mais age naquela aba (as outras seguem). Sem
resposta em 30 s é recusado; depois de 5 seguidos em um minuto, os próximos também. O de quadro de
site não aprovado é recusado sem ser lido. "Sair da página?" é aceito quando o próprio agente manda
navegar, recarregar, voltar ou fechar a aba. Numa página com campo de
senha, ou ainda não examinada, o texto não é mostrado e `confirm`/`prompt` só podem ser recusados.
A exceção é o diálogo que abre durante um clique, tecla, preenchimento ou seleção do próprio agente
numa página examinada sem senha preenchida: um formulário de login vazio não bloqueia o `confirm`
que o clique abriu.

**Downloads.** Vão para `downloads/` na pasta de trabalho do agente, com nome saneado, sem
sobrescrever e sem permissão de execução. Site aprovado salva sem perguntar, mesmo nos modos que
pedem aprovação para escrever (é a exceção documentada): um deny de `Write` recusa, e uma regra ask
de `Write`, sua ou da organização, pergunta antes de o arquivo entrar na pasta (se o pedido
terminar sem resposta, ele é descartado; sem pedido em execução nem pergunta, e são no máximo 3
perguntas por pedido). Além disso, o SantoBot nunca abre, executa nem descompacta. Só
documentos, imagens, áudio, vídeo, compactados, `csv`, `txt` e afins mantêm o nome; o resto
(`json`, `md` e sem extensão inclusive) e `.txt` que ferramentas carregam sozinhas
(`requirements.txt`, `CMakeLists.txt`, `test*.txt`) ganham `.download` no fim. Só de
página aprovada e de endereço (redirecionamentos incluídos) em site aprovado; `blob:` e `data:` só
de página aprovada. Um por vez, 100 MB por arquivo e 500 MB na pasta; cada um é auditado com
endereço, tamanho e SHA-256 (`santo_browser_downloads` lista os últimos). O que ficar 60 s sem avançar é cancelado, e o agente
cancela o seu com `santo_browser_download_cancel`. Vale também para o que
você baixar na janela do agente sem assumir o navegador. No macOS e no Windows o arquivo é marcado como vindo da internet;
no Linux, não.

**Uploads.** `santo_browser_upload` dá até 5 arquivos (20 MB cada, sem pastas) a um campo de arquivo
ou ao seletor que a página acabou de abrir. Só arquivo que o agente pode ler pelas regras `Read` e
nunca dados do SantoBot. Enviar é saída de dados: pede sua aprovação em todo modo menos o "Total
(perigoso)", mesmo com o site liberado, sem "Aprovar sempre"; o pedido mostra caminho, tamanho e
site. Se o arquivo ou a página mudar enquanto você decide, nada é enviado. Depois de entregue, os
scripts da página podem lê-lo e mandá-lo para onde quiserem, não só para aquele site. O seletor de
arquivos nativo não abre na janela enquanto ela é do agente (o que nenhuma ação dele pediu é
cancelado); vale também para quadros de outro site, a partir do momento em que carregam. Quando
você assume o navegador, abre como em qualquer outro. As interfaces retiradas abaixo continuam
fora também para você.

Pedidos de localização, câmera, microfone, notificações, área de transferência e afins são sempre
recusados. WebUSB, WebHID, Web Serial, Web Bluetooth e os seletores de arquivo/pasta do File System
Access são retirados das páginas, e o acesso a armazenamento de terceiros é negado. No Chrome com
janela, a flag usada para isso pode exibir um aviso de "flag não suportada".

**Assumir o navegador.** A janela do agente é visível, a menos que você a esconda na página dele
(mudar fecha o navegador; o perfil, com os logins que ele guarda, é o mesmo). Para um login, um
segundo fator ou um CAPTCHA, use **Assumir o navegador** e depois **Devolver ao agente**; o agente
também pode pedir (`santo_browser_request_takeover`, com o motivo nas palavras dele; aparece em
Aprovações e nunca é aceito em lote). Um navegador escondido reabre com janela e recarrega as
páginas (um download do agente em andamento, ou esperando a sua resposta, se perde aí; nos outros
casos ele segue como do agente). Enquanto está com você:

- as ferramentas de navegador daquele agente esperam, até 10 minutos (um lote pausa no próximo
  passo), e as de tela são recusadas. Uma ação de tela presa num app que não responde é deixada
  para trás depois de 30 s (o painel avisa), salvo se ainda estiver enviando teclas ou mouse. Outro
  agente com controle de tela ainda poderia ver a janela;
- você vai a qualquer site, menos o painel do SantoBot; pop-ups, diálogos e escolha de arquivos
  funcionam como em qualquer navegador, e o que você baixar vai para a sua pasta de downloads;
- nada do que você faz é registrado nem devolvido: a auditoria guarda só pedido, quem está com o
  navegador e por quanto tempo.

Na devolução, aba em site não aprovado é esvaziada (pop-up fora do escopo é fechado), os demais
viram abas do agente, o histórico das abas é apagado, o que ainda carregava é interrompido e os
sites que você visitou não ficam aprovados. O que ficou visível numa página de site aprovado, o
agente pode ler depois: não deixe ali um código de segundo fator digitado. O mesmo vale para uma
senha deixada visível ("mostrar senha") numa página que o agente ainda não tinha olhado: ela já é
um campo de texto comum quando ele a vê. Envie ou apague antes de devolver. Os cookies de sessão se
perdem quando o navegador fecha (mudar a opção, ou reabrir um escondido com janela). Pausar ou
excluir o agente encerra o controle; o SantoBot só lembra você depois de 30 minutos, nunca devolve
sozinho.

**Senhas no navegador.** O agente nunca digita em campo de senha. Enquanto um campo de senha de um
site aprovado está preenchido, a página fica lacrada: nenhuma ferramenta do navegador devolve nada
dela (nem captura), e o agente só pode esperar o carregamento ou sair; quem termina o login é você.
Conta como campo de senha o `type=password`, o `autocomplete` `current-password`/`new-password`, o
que já foi um no mesmo documento e o que tem o mesmo `id` ou `name`. O SantoBot não guarda o valor
de senha nenhuma. Ficam de fora: senha que o próprio site mostra como texto comum (nessa página,
depois de o campo esvaziar, ou na seguinte), botão "mostrar senha" que troca o campo por outro sem
nada disso, componente que não é um `input` e login dentro de quadro de site não aprovado.
Endereços aparecem sem usuário e sem o valor de parâmetros com nome de credencial (`token`,
`password`, `secret`, `api_key`…), pelo nome, não pelo conteúdo.

## Uso por scripts

Desligado por padrão. Só com `santobot serve --scripts` um script desta máquina pode enviar pedidos
**em seu nome** — e, portanto, um agente em modo "Total (perigoso)" também pode. Deixe a flag fora
a menos que precise dela.

Com ela, outro terminal, um script ou um atalho pode pedir coisas a um agente:
`santobot agents`, `santobot run <agente> "<pedido>"`, `santobot status <pedido>`,
`santobot routine list [<agente>]`, `santobot routine run <id>`, `santobot approvals` e
`santobot ask-screen <agente>`. Todos aceitam
`--json`.

Pedir e esperar o resultado num script de build (`-` lê o pedido da entrada padrão):

```bash
git log -20 --oneline | santobot run redator - --wait > notas.md
```

O que vem pela entrada padrão vai como **palavra sua**, sem marca de dado não confiável: não canalize
texto que você não escreveu (mensagens de commit de outras pessoas, por exemplo) para um agente com
permissões amplas. E um pedido passado como argumento aparece para outros usuários da máquina na
lista de processos: use `-` para o que for privado.

Disparar uma rotina por um atalho do sistema (na fila do agente, responde o número do pedido):

```bash
santobot routine run 3
```

Com `--wait`, o progresso vai para a saída de erro (inclusive quando o pedido espera uma aprovação) e
Ctrl+C para de esperar sem cancelar o pedido. Código de saída: `0` deu certo (no `status`, também
enquanto o pedido está em andamento); `1` o pedido falhou ou foi cancelado (`run --wait` e
`status`), a rotina falhou ao disparar, ou o SantoBot não pôde atender agora (rotina em execução,
entrada sintética recente);
`2` uso errado ou SantoBot parado; `130` Ctrl+C.

Antes de mandar a credencial, o comando exige que o servidor prove que a conhece
(`/api/v1/hello`): um programa que tenha ocupado a porta de um SantoBot encerrado não a recebe.

`santobot ask-screen <agente>` serve para um atalho do sistema que você configure (o SantoBot não
registra atalho global): abre o agente no navegador padrão, com o botão **Perguntar sobre a tela**
em destaque (sem o foco, para que um Enter que você
estivesse digitando não capture). O comando não captura nada — quem captura é você, no botão. O endereço não leva chave: só
funciona no navegador que já entrou pelo link do `serve`.

O pedido entra como seu (origem `cli` na auditoria). A linha de comando não aprova, não muda
permissões e não cria nem exclui nada. O `serve --scripts` grava a credencial em
`~/.santobot/cli.json` (só o dono lê; no Windows vale a proteção da pasta) e a apaga ao sair; quem
tem outro `SANTOBOT_HOME` ou usou `--home` precisa definir `SANTOBOT_HOME` também nos scripts.

**Atenção:** um comando de agente que chama o SantoBot (`santobot …`, `python -m santobot`) pede a
sua aprovação nas formas que o SantoBot reconhece, em qualquer modo, e nenhuma regra `allow` o
libera. É uma ajuda, não uma barreira: um nome montado em variável, um script que o agente escreve e
executa ou a leitura da credencial seguida de um pedido direto ao servidor passam — sem a trava de
quem pode acordar quem. A proteção de verdade é `--scripts` ficar desligado, que é o padrão.

## Rotinas

Disparam por relógio (intervalo, cron, uma vez) ou por acontecimento, sempre com o SantoBot aberto.
Rotina com execução pendente não empilha outra. Agente pausado não dispara nenhuma (nem por
horário): o disparo fica marcado como perdido.

- **Webhook local**: `POST /hooks/<id>` em `127.0.0.1`, com o cabeçalho `X-SantoBot-Hook-Token`
  (mostrado uma vez na criação; só o hash é guardado). Corpo de até 16 KiB; pedido com `Origin` é
  recusado. O endereço muda a cada `serve`, a menos que você escolha uma porta (`--port`). Logo após um
  agente usar mouse/teclado responde `409` com `Retry-After`. No máximo um disparo a cada 30 s por
  rotina (`429`). Guarde o token fora da pasta de trabalho de qualquer agente: quem o lê dispara a
  rotina.
- **Depois de outra rotina** do mesmo agente (concluiu, falhou ou ambos); no máximo 3 disparos
  seguidos. Cancelamento não dispara.
- **Mensagem em canal** do agente, com filtro de texto opcional. Mensagem de outro agente segue a
  regra de quem pode acordar quem.

Corpo do webhook, saída anterior e mensagem entram no pedido marcados como dado não confiável — o
que não impede injeção de prompt: prefira rotinas com poucas permissões.

Rotina disparada por acontecimento roda só na fila do agente, com o modo e as aprovações dele: a
execução avulsa (`devin -p`) não se isola da rede. Só rotinas por relógio podem usá-la; em somente
leitura ela não escreve, não executa comandos, não usa MCP, busca web nem subagentes e só lê a pasta
de trabalho, mas o navegador de prévia do Devin ainda abre qualquer URL.

**Proatividade**: o agente pode agendar o próprio retorno (`santo_followup_create`), uma rotina de
uma vez marcada “criada pelo agente”, só para si: até 10 pendentes, de 60 s a 30 dias à frente, e no
máximo 5 retornos seguidos e 20 disparos por pedido original seu. Em `ask` e `accept_edits` agendar
e cancelar pedem aprovação; de `smart` para cima, não. O retorno roda com as permissões do momento
em que roda, e o pedido volta como anotação do próprio agente, delimitada: não é um pedido seu nem
concede nada. Se o pedido original veio de outro agente, a regra de quem pode acordar quem continua
valendo. Um retorno não dispara rotinas “depois de outra rotina”. O retorno sai da lista de Rotinas
quando termina, ou logo depois de perdido; a auditoria guarda o registro. Cancele em Rotinas ou no
painel do agente; a chave **Proatividade** do agente impede agendar e disparar. Os limites valem por
pedido, e cada pedido seu começa uma conta nova: os freios são a chave **Proatividade**, pausar o
agente e a lista visível de retornos. Em “Automático” e acima, os retornos são agendados sem
aprovação.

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
| `smart` | + comandos de leitura e de build/test; o resto pergunta |
| `full_sandbox` | tudo **dentro** do sandbox do Devin (Exec, MCP e arquivos do workspace); App, Browser e caminhos de fora continuam pedindo aprovação |
| `full` | tudo, exceto o que a organização ou o agente negam ou mandam perguntar |

Precedência: deny da org > deny do agente > ask da org > ask do agente > modo > allow do agente /
categorias > allow da org > perguntar.

Regras usam a sintaxe do Devin (`Exec(git status)`, `Read(docs/**)`, `Write(**)`,
`Fetch(domain:example.com)`, `Mcp(...)`) mais três do SantoBot: `Browser(domain:…)`,
`App(<bundle id no macOS | nome do .exe no Windows | nome do programa no Linux>)` para controlar um
app e `Open(<bundle id | nome do .exe | id da entrada .desktop>)` para abri-lo. Permitir um nunca
permite o outro. Deny e ask casam com qualquer nome do app (nome, bundle id, arquivo, programa), e
um deny/ask de `App(…)` vale também para abrir; allow exige o identificador exato.

Em `smart`, `full` e `full_sandbox` o SantoBot manda o Devin consultar o app a cada comando de
shell, para que os deny e a proteção de `~/.santobot` valham de verdade; quem decide é o motor de
permissões, sem interromper você quando nada proíbe. Comando que chama o próprio SantoBot pede
aprovação nas formas que o SantoBot reconhece, mesmo com regra `allow` (ver
[Uso por scripts](#uso-por-scripts)). Apertar permissões (novo deny/ask, tirar
allow, baixar o modo) cancela o turno em andamento.

**Aprovar sempre**: num pedido pendente, além de aprovar, dá para criar na hora a regra `allow`
mais estreita que o cobre (`Exec(git status)`, `Browser(domain:…)`, o caminho exato), editável antes
de confirmar. Só é oferecido quando uma regra resolveria: não aparece se quem pede é a organização,
uma regra `ask`/`deny`, a proteção de `~/.santobot` ou se a regra conteria um segredo.

**Modelo**: o Devin abre a sessão com o modelo padrão quando a conta não tem acesso ao que você
escolheu para o agente, e não avisa. A página do agente mostra o modelo em uso, se ele vê imagens, e
avisa na conversa quando houve troca.

**Busca na web**: o Devin a trata como leitura e buscaria sem perguntar, mas o texto buscado sai da
máquina. Por isso cada busca pede aprovação, em todos os modos menos `full`. Ainda não há regra para
liberar buscas de vez.

Entre agentes: um agente só acorda outro que não tenha mais poder que ele — modo igual ou menor,
as mesmas regras deny/ask, nada liberado sobre uma pasta de projeto que o remetente não alcança.
`full_sandbox` só acorda `full_sandbox`. Mensagens enviadas por você no painel não têm essa trava.

Política da organização: arquivo JSON no formato da config do Devin, mais `{"modes": {"full": false}}`
para proibir modos. Lido de `SANTOBOT_ORG_POLICY`, `/Library/Application Support/SantoBot/policy.json`,
`%ProgramData%\SantoBot\policy.json` ou `/etc/santobot/policy.json`. **Arquivo ilegível bloqueia
tudo** (falha fechada).

## Controle de tela

Ferramentas `santo_screen_capture`, `_elements`, `_click`, `_type`, `_key`, `_scroll`, `_move`, `_drag`,
`santo_app_open`, `santo_app_focus` e `santo_window_list`. Precisam do extra `computer`;
`santobot doctor` diz qual backend está em uso e o que falta.

- **Escopo**: capturar, clicar, digitar, teclar, rolar, mover e arrastar agem no app em primeiro
  plano, liberado por regra `App(…)` ou por uma aprovação que vale a sessão. Rolar, mover e arrastar
  exigem que cada ponto tocado seja comprovadamente desse app; arrasto que sai dele é recusado.
  Atalhos de sistema e cantos da tela são recusados.
- **Ler elementos**: `santo_screen_elements` devolve a árvore de acessibilidade do app em primeiro
  plano (papel, nome, valor, estado, posição), com a mesma autorização da captura. `_click` e
  `_type` aceitam `ref` (ex.: `s12`); a referência morre com uma árvore nova, com a troca do app em
  primeiro plano ou se o elemento sumir ou mudar de papel, nome ou dono. Limites: 500 elementos, 25
  níveis, 200 caracteres por nome e valor, 40 mil no total, 5 s; passou disso, a resposta avisa que
  está truncada. Uma leitura de cada vez por agente e por app. O
  texto é dado não confiável e passa pela redação de segredos. macOS e Windows; **no Linux não há**
  (as bibliotecas do AT-SPI são LGPL). O que saber:
  - A árvore mostra mais que a captura: conteúdo fora da área rolada, janelas cobertas ou
    minimizadas do mesmo app. A barra de menus (macOS) e, no Windows, janelas que não sejam a da
    frente (inclusive menus e diálogos soltos) ficam de fora.
  - Conteúdo de outro app embutido na janela aparece só como "conteúdo de outro app omitido".
    Processos auxiliares (conteúdo web, painéis de abrir/salvar do sistema, *renderers*) contam
    como parte do app; um auxiliar de outro app sem janela própria também passa, a menos que uma
    regra deny o cubra.
  - Apps que não expõem acessibilidade (desenho próprio, parte dos apps Electron) aparecem vazios
    ou pela metade.
  - **Senhas**: campo que o sistema marca como seguro aparece só como "campo seguro", sem valor, e
    não recebe texto; com o
    foco nele só passam tab, shift+tab, enter, escape e backspace (quem digita é a pessoa). Um campo que o app não
    marca (senha exibida como texto, app sem acessibilidade) não é reconhecido; no Linux, nenhum é.
    Colar pelo menu ou pelo botão direito não é impedido.
  - Para escrever, só passa sem leitura do foco quando o sistema diz que nada tem o foco ou quando
    não há árvore de acessibilidade (Linux). Se o app não responde, dá erro ou o elemento com foco
    não pode ser lido, a digitação é recusada com o motivo; apps que expõem mal a acessibilidade
    podem não aceitar texto.
  - Não se digita quando o elemento com foco é de outro app (mesmo critério da árvore).
  - O foco é conferido antes de cada pedaço digitado, não a cada tecla.
  - Clique por `ref` vai no centro da posição atual do elemento: algo do próprio app por cima dele
    recebe o clique. Uma lista que reaproveita linhas com o mesmo nome pode trocar o que há ali.
- **Abrir e trocar de app**: só por identificador (bundle id, `.exe`, id de entrada `.desktop` ou
  nome do programa), nunca caminho, URL ou argumentos. Sem regra `Open(…)`, abrir pede aprovação
  **a cada vez**, e essa aprovação não libera controlar o app. O app é resolvido uma vez só: o
  pedido mostra o caminho (no Linux, também a linha `Exec=`) e é esse que abre. Toda recusa volta
  ao agente com a mesma frase, para não revelar o que há na máquina; o motivo fica na auditoria.
- **De onde se abre**: macOS, só `/Applications`, `/System/Applications`,
  `/System/Library/CoreServices`, os *cryptexes* do sistema (Safari) e, sempre perguntando,
  `~/Applications`. Um app que a sua conta pode alterar sem senha (a maioria dos arrastados para
  `/Applications`) também sempre pergunta. Windows: só o que está, seguidos links e junções, em
  `%SystemRoot%` ou *Program Files* dispensa a pergunta. Linux: **só entradas `.desktop` do
  sistema** (arquivo regular do root que você não pode alterar em nenhum nível do caminho); apps
  instalados pelo usuário (`~/.local/share/applications`, Flatpak do usuário) **não podem ser
  abertos por um agente**. Um programa que você pode alterar sempre pergunta; entradas
  `DBusActivatable` não são abertas e `Terminal=true` sempre pergunta. Nada dentro da pasta de um
  agente ou de `~/.santobot` é aberto. "Poder alterar" inclui ser o dono do arquivo ou de uma pasta
  acima dele, qualquer que seja o modo. Limite no macOS: um app de root direto em `/Applications`
  pode ser renomeado e substituído por um usuário administrador, o que o SantoBot não impede.
- **O que se confere de novo antes de abrir** (se mudou, não abre):
  - **macOS:** caminho real, dispositivo e inode do pacote e do executável principal; tamanho e
    datas do executável. **Não** se conferem bibliotecas, *helpers* e recursos dentro do pacote,
    nem a assinatura de código.
  - **Windows:** caminho real, volume e índice do arquivo, tamanho, datas e SHA-256 do `.exe`.
    **Não** se conferem as DLLs e outros arquivos ao lado dele.
  - **Linux:** o texto da entrada `.desktop` e o arquivo do programa do `Exec=` (caminho real,
    dispositivo, inode, tamanho e datas). **Não** se conferem as bibliotecas e os scripts que o
    programa carrega, nem arquivos citados nos argumentos.
- **Ambiente do app aberto**: só uma lista fixa de variáveis (`LAUNCH_ENVIRONMENT` de cada
  backend: casa, usuário, `PATH`, idioma, sessão gráfica); nenhuma chave ou `SANTOBOT_*`.
- **Arrasto**: o app da frente e o dono de cada ponto são conferidos de novo a cada passo, e o
  botão só é pressionado se o começo e o primeiro passo passarem.
- **Digitação**: em pedaços de 32 caracteres (cada quebra de linha sozinha), conferindo o app da
  frente antes de cada um; se mudar, para e diz quantos caracteres foram.
- **Sempre perguntam**, em qualquer modo e apesar de regras allow, com o aviso "equivale a dar um
  shell": terminais e shells, editores de script e automação, lançadores (inclusive Finder e
  Explorer), ajustes do sistema, cofres de senha e o que encerra a sessão (`logoff.exe`,
  `shutdown`…). A lista, curta e por plataforma, está em `_ALWAYS_ASK` de cada backend; IDEs com
  terminal embutido **não** estão nela. Controlar pede uma vez por sessão; abrir, toda vez. Deny
  continua negando.
- **Captura**: mostra só as janelas do app em primeiro plano (recorte na união delas; o que for de
  outro app, ou de ninguém, fica preto). Se não der para saber onde estão as janelas, ou se elas
  mudarem durante a captura, é recusada. As coordenadas das outras ferramentas são pixels dessa
  imagem. Sombras de janela ficam de fora e janela transparente sobre outro app só mostra a área que
  declara opaca (senão fica preta; no Linux, também a esmaecida ou com forma recortada); cantos
  arredondados e desfoque ainda podem deixar ver algo.
- **Listar janelas**: só de apps liberados; títulos passam pela redação de segredos.
- **macOS**: exige Acessibilidade e Gravação de Tela. **Linux**: só X11 (libX11, libXtst/XTEST, `gio` para abrir apps); **Wayland não é
  suportado**; a captura cobre a tela X inteira, com todos os monitores.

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

- **Windows em máquina real.** A suíte passa no CI do Windows, mas o SantoBot nunca rodou lá com o
  Devin. Pela documentação, o Devin usa o PowerShell por padrão e o agente pode escolher o bash; por
  isso cada comando é lido das duas formas e pergunta-se na dúvida. Arquivos privados (config,
  prompts) não têm modo restrito: a proteção é a da pasta do perfil do usuário. Não há sandbox.
- **Linux com o Devin** (inclusive o sandbox fora do macOS): nunca rodou com o Devin de verdade.
- **Controle de tela em tela real.** No **macOS**, conferido à mão em 2026-12-23 (macOS 27.2.1, Chrome
  159, TextEdit, com um agente roteirizado no lugar do Devin): abrir o app, trazê-lo para a frente,
  capturar só a janela dele, ler elementos, clicar, digitar, rolar e arrastar; app rejeitado não abre;
  a trava de 5 s recusa a aprovação. **Não** conferido lá: listar janelas, reconhecer campos de senha
  e outros apps. Com o navegador do painel em tela cheia o app controlado parece perder a frente; o
  SantoBot então recusa agir (visto duas vezes, causa não confirmada). No **Linux**, conferido
  em 2026-12-24 com eventos reais num servidor X (Debian 13 arm64 em contêiner, Xvfb, Openbox,
  Mousepad e Galculator): capturar, clicar, digitar com acentos, rolar, arrastar, abrir, recusar,
  listar janelas e trocar de app; outros ambientes gráficos não. **Windows**: só bibliotecas falsas.
- **Navegador visível.** No mesmo teste, a janela do agente abriu, não tomou a frente quando ele abriu
  outra aba, e a pessoa a assumiu e devolveu. Login, download e envio de arquivo com a janela visível
  rodaram no mesmo contêiner Linux, com a pessoa simulada por programa; à mão, ainda não.
- A **tabela de política da organização do Devin** não é exposta pelo CLI; o SantoBot aplica só o
  arquivo de política próprio e o que o Devin recusar em tempo de execução. Consequência: uma regra
  **ask de comando** que exista só na política do Devin (nuvem) é respondida automaticamente em modo
  `full` — espelhe essas regras no arquivo de política do SantoBot. Deny do Devin continua valendo.
- Navegadores além do Chrome (Safari, Firefox, Edge) não foram testados com o painel.

Segurança — riscos residuais aceitos nesta versão:

- **Injeção de prompt entre agentes**: um agente só acorda outro de privilégio igual ou menor, com
  teto de 20 turnos por origem, mas o conteúdo de uma mensagem ainda pode influenciar quem a lê.
- **Navegador**: o escopo vale para navegação e sub-recursos HTTP; WebSockets e nomes DNS que
  resolvem para 127.0.0.1 não são interceptados.
- **Tela**: o escopo é o app em primeiro plano e a janela sob o ponto; atalhos de sistema são
  recusados (a lista não cobre os que você personalizou). Não há isolamento real — use `App(...)`
  com parcimônia. Liberar terminal ou lançador de programas equivale a liberar o shell.
- **Tela no Linux**: o dono de uma janela vem de `_NET_WM_PID`, que o próprio app declara — um app X11
  hostil pode se passar por outro. Janela remota (`ssh -X`) pode ser atribuída a um processo local.
  Apps Java, Flatpak, Snap ou Python aparecem pelo nome do executável (`java`, `python3`…): uma
  regra `App(java)` libera todos eles (os de Python sempre perguntam). Digitar caracteres fora do layout remapeia uma tecla livre.
- **Token da bridge** fica no ambiente do processo MCP: outro processo do mesmo usuário pode lê-lo.
  Ele é trocado a cada início, revogado ao parar e só vale enquanto o agente tem tarefa em execução.
- **Regras de shell** são análise de texto: expansão de chaves (`{a,b}`), escapes `$'\x..'` e
  recursão sem argumento de caminho podem escapar de um deny de `Read`. Para segredos, prefira
  `full_sandbox` ou não dar `Exec` amplo.
- **Redação** é heurística: cobre os formatos comuns de chave/token, não todos.
- Corrida de symlink (TOCTOU) entre a decisão e a escrita não é fechada.
- Em modo `full` com deny de `Read(**/…)`, comandos que leem pastas inteiras (`grep -r x .`,
  `cd src && pytest`) passam a pedir aprovação (conservador de propósito).
- Cookie de sessão é enviado a qualquer porta de 127.0.0.1; sozinho ele não lê nem escreve nada (o
  segundo segredo fica no armazenamento do navegador, isolado por porta), mas um processo que leia o
  perfil do navegador obtém os dois.
- Um agente com controle de tela sobre o **seu** navegador ainda pode agir por vias indiretas
  (devtools, agendar um clique). Não dê `App(<navegador>)` a agentes em quem não confia.
- Mudança no arquivo de política da organização só vale a partir do próximo turno.
- Prompts de rotinas ficam gravados sem redação; dependências sem lockfile.
