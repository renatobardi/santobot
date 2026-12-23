# Design da interface do SantoBot

A interface local (`src/santobot/web/`) segue o **DS Kubo v3**. Este documento registra as
decisões do dono, de onde veio cada coisa e onde o SantoBot se desvia do DS.

Referência: `kubo/docs/design/v3/` (tokens e componentes) e `kubo/docs/kubo-design-system.md`
§0 (Direção B v2), no repositório do Kubo.

## Decisões do dono

Registradas em 2026-12-22 (issue #35).

| Tema | Decisão | Consequência |
|---|---|---|
| Marca | Sakura do Kubo + a palavra "SantoBot" | O favicon e o glifo vêm de `kubo/docs/design/v3/assets/favicon.svg`. Sem marca própria. |
| Licenças de assets | Exceção escrita só para assets estáticos: OFL-1.1 (fonte Inter) e ISC (ícones Lucide) | Arquivos de licença em `static/vendor/`; `scripts/check_licenses.py --assets` confere. A regra das dependências Python não muda. |
| Tema escuro | Seguir o sistema (`prefers-color-scheme`), sem botão | Desvio do DS, que usa a classe `.dark` com escolha salva. |

As exceções de marca e de licença estão escritas em [`CLEANROOM.md`](../../CLEANROOM.md).

## Tokens

`static/app.css` começa pelos tokens. Cores e raios são os do DS, **valores intactos**,
copiados de `kubo/docs/design/v3/tokens/colors.css` e `radius.css` em 2026-12-22 (revisão
`678f19d` do Kubo). A escala de texto vem de `typography.css`. O bloco `.dark` do DS virou
`@media (prefers-color-scheme: dark)`.

**Cor só com significado.** A interface é stone e preto. Cor aparece em três lugares: o glifo
sakura (só no logo), o destrutivo e os estados abaixo.

### Tokens de produto

O DS não tem cor para aviso nem para "ok" — só `--destructive`. Estes são do SantoBot e valem
apenas em tags e avisos de estado:

| Token | Uso | Contraste claro | Contraste escuro |
|---|---|---|---|
| `--status-warn` sobre `--status-warn-soft` | pausada, perguntar, perdida, aviso | 6,0:1 | 8,0:1 |
| `--status-ok` sobre `--status-ok-soft` | em execução, concluída, permitir, OK | 6,8:1 | 8,6:1 |
| `--destructive-foreground` sobre `--destructive` a `--destructive-tint` | falhou, bloquear, excluir, modos totais | 5,5:1 | 6,4:1 (card) |
| `--font-mono` | `code`, `pre`, pedido de aprovação | — | — |

`tests/web/test_design.py` recalcula os contrastes a partir do CSS e falha abaixo de 4,5:1 (AA).

### Tipografia

Inter Variable servida daqui (`static/vendor/InterVariable.woff2`, cópia de
`kubo/docs/design/v3/fonts/`, OFL-1.1), sem pedido externo. Corpo em 14 px; h1 20 px/600,
h2 16 px/500, h3 14 px/600, com `letter-spacing: -0.025em`; meta e dicas em 12 px.

## Componentes

Sem build de frontend: as receitas do DS (`kubo-design-system.md` §3 e `v3/components/`) são
classes escritas à mão em `static/app.css`. Os templates não carregam estilo nenhum (a CSP é
`default-src 'self'` e um teste proíbe `style=`).

| Componente | Receita aplicada |
|---|---|
| Botão | pílula `--radius-4xl`, 36 px (`.sm` 32 px nas linhas), 14 px/500, afunda 1 px, `disabled` a 50% |
| `button.primary` | `--primary` / `--primary-foreground`, hover a 80% |
| Botão sem classe | variante *outline*: `--border`, fundo `--input` a 30% |
| `button.danger` | tingido: `--destructive` a 10% (20% no escuro), hover +10% |
| Campo, select | pílula, borda `--input`, fundo transparente; textarea em `--radius-2xl` |
| Card | `--radius-2xl`, anel de 1 px em `--foreground` a 10%, sem borda nem sombra |
| Tag e contador | pílula 12 px/500; variantes secondary, destrutiva tingida, `--status-*` |
| Aviso | `--radius-xl`, tingido por variante |
| Foco | anel de 3 px em `--ring` a 50%, igual em todo controle |
| Progresso | `data-busy` no botão que enviou: rótulo some, spinner na cor do rótulo, opacidade 0,7; o segundo envio é engolido. Um ouvinte de `submit` em `app.js` cobre todo formulário. Com `prefers-reduced-motion` o giro desacelera, não some |
| Ícones | Lucide (ISC), num sprite em `static/vendor/lucide.svg`; sempre decorativos, ao lado do texto |
| Avisos | card no fim de Aprovações: estado da permissão, botão "Ativar avisos" (só o clique pede a permissão) e três caixas `.check`. Contador no título da aba e região `aria-live` única (`#anuncio`), sem interruptor |
| Cabeçalho de página | macro `page_head` em `_macros.html`: h1, linha de apoio, separador |
| Composer | padrão `ChatInput`: textarea e botão redondo no mesmo contêiner, dica em 12 px |
| Pergunta sobre a tela | botão `.sm` acima do composer; a captura e o recorte são `canvas` pintados pelo `app.js` (a imagem só é lida com o token, e a CSP não aceita `blob:` nem `data:`); marcar é arrastar ou os quatro campos numéricos |

## Desvios do DS

| Desvio | Motivo |
|---|---|
| `--destructive-foreground` e `--destructive-tint`, tokens novos | O texto `--destructive` sobre o próprio tom a 10% fica em 4,0:1 no claro e 4,5:1 no escuro sobre card: abaixo do AA. O fundo continua sendo o `--destructive` do DS; só o texto é mais escuro (mais claro no tema escuro). |
| Mono pela pilha do sistema | O DS não define fonte mono. |
| Sem bottom tab bar abaixo de 48 rem | São 6 destinos e o uso é em desktop local; a navegação vai para o topo, em linha. |
| Sem sidebar colapsável e sem breadcrumb | Não há hierarquia que peça. |
| Composer sem botão de anexo; dica em 12 px, não 10 px | Não há anexos; 10 px fica abaixo do mínimo legível adotado aqui. |
| Meta da mensagem fora da bolha | `--muted-foreground` sobre `--muted` dá 4,4:1, abaixo do AA; sobre o card dá 4,8:1. |
| Tema pelo sistema, sem classe `.dark` nem botão | A CSP proíbe script inline; a classe só entraria depois do `app.js` e a tela piscaria clara a cada navegação. |

## Glossário

PT-BR é só apresentação; identificadores, rotas e tipos de evento ficam em inglês (rótulo "Rotinas"
→ rota `/routines`).

| Termo | Significado |
|---|---|
| Agente | Assistente com pasta, fila, memória e permissões próprias. |
| Fila | Pedidos de um agente, executados um por vez. |
| Pedido | Item da fila. |
| Rotina | Pedido agendado para um agente. |
| Retorno | Rotina de uma vez que o agente agenda para si. |
| Proatividade | Chave do agente: se ele pode agendar retornos. |
| Canal | Mural compartilhado entre agentes. |
| Tarefa | Item de canal, com um único dono. |
| Memória | O que o agente guarda entre conversas. |
| Captura | A tela inteira, na memória por no máximo 2 minutos enquanto você marca a área. |
| Recorte | A área marcada de uma captura: a única parte que é guardada e enviada. |
| Assumir o navegador | Você passa a usar o navegador do agente; ele espera. |
| Devolver ao agente | O agente volta a ter o navegador. |
| Aprovação | Sua decisão sobre uma ação que o agente quer fazer. |
| Aviso | Notificação do navegador de que um agente precisa de você. Traz só o nome do agente e o tipo. |
| Pasta de trabalho | Pasta em que o agente trabalha. |
| Modo | O que o agente faz sem perguntar. |
| Perguntar | Modo: pede aprovação fora das categorias liberadas. |
| Edição livre | Modo: também edita arquivos da pasta de trabalho. |
| Automático | Modo: também roda comandos de leitura, build e teste. |
| Total (perigoso) | Modo: faz tudo o que as regras não negam nem mandam perguntar. |
| Total em sandbox | Modo: como o total, dentro do sandbox do Devin. |
| Execução avulsa | Rotina rodada fora da fila, com `devin -p`. |

Os nomes dos modos (proposta da issue #42) foram confirmados pelo dono em 2026-12-22.

## Capturas

`docs/design/capturas/ds-kubo/`: `antes/` (a interface anterior, 1280 px) e `depois/` (todas as
páginas, claro e escuro, em 1280 e 390 px), com dados de exemplo. Nome do arquivo:
`<página>-<tema>-<largura>.png`.
