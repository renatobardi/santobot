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

## Desvios do DS

| Desvio | Motivo |
|---|---|
| `--destructive-foreground` e `--destructive-tint`, tokens novos | O texto `--destructive` sobre o próprio tom a 10% fica em 4,0:1 no claro e 4,5:1 no escuro sobre card: abaixo do AA. O fundo continua sendo o `--destructive` do DS; só o texto é mais escuro (mais claro no tema escuro). |
| Mono pela pilha do sistema | O DS não define fonte mono. |
| Tema pelo sistema, sem classe `.dark` nem botão | A CSP proíbe script inline; a classe só entraria depois do `app.js` e a tela piscaria clara a cada navegação. |
