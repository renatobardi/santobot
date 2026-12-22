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

## Desvios do DS

| Desvio | Motivo |
|---|---|
| Tema pelo sistema, sem classe `.dark` nem botão | A CSP proíbe script inline; a classe só entraria depois do `app.js` e a tela piscaria clara a cada navegação. |
