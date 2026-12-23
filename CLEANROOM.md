# Política clean-room do SantoBot

Política de engenharia do projeto. **Não é parecer jurídico.**

## Princípio

O SantoBot é uma implementação independente, escrita do zero. Ele orquestra o
**Devin CLI** como programa externo, instalado separadamente pelo usuário, apenas
pelas interfaces públicas:

- `devin acp` — Agent Client Protocol sobre stdio;
- `devin -p` — modo de impressão;
- flags e arquivos de configuração documentados.

## O que clean-room significa aqui

Não entra no repositório:

- código, prompts, assets ou textos copiados de produtos proprietários ou de outros
  produtos de workspace de agentes, **mesmo que o código-fonte esteja visível**;
  - exceção (decisão do dono em 2026-12-22, issue #35): os tokens de design, o glifo
    sakura e o favicon do **DS Kubo**, que é do mesmo dono. A origem de cada cópia fica
    registrada em `docs/design/README.md`;
- nada obtido por descompilação ou engenharia reversa de binários.

## Fontes permitidas

- Documentação pública (Devin CLI, Python, bibliotecas usadas, sistemas operacionais).
- Especificações públicas de protocolos (ex.: Agent Client Protocol, JSON-RPC 2.0, MCP).
- Observação caixa-preta do comportamento do CLI pela interface pública: o que se
  envia e o que se recebe.

- Documentação pública de **outros produtos** de agentes (README, site, documentos de
  arquitetura publicados), só para saber **o que** eles fazem. Decisão do dono em 2026-12-22
  (issue #51). Nunca para saber **como**: o código deles continua fora, mesmo visível, e nada
  do texto é copiado — o comportamento desejado é descrito nas issues com palavras próprias.

Fatos observados que viram requisito devem ser registrados em `docs/`, com versão
do CLI e sistema operacional.

## Licenças de dependências

Permitidas: **MIT, BSD, Apache-2.0 e PSF**.

- Vale para todo o fecho de runtime distribuído, inclusive dependências transitivas
  e os extras `browser` e `computer`.
- Copyleft e afins (**GPL, LGPL, MPL**) não são permitidos, nem como transitivos.
- Qualquer outra licença (ex.: ISC) ou licença não identificada também é recusada.
- O CI aplica a regra com `scripts/check_licenses.py` em Linux, macOS e Windows,
  pois as dependências mudam por plataforma. Na dúvida, o script reprova.
- Ferramentas de desenvolvimento (extra `dev`) não são distribuídas e ficam fora
  da checagem.

### Exceção: assets estáticos da interface

Decisão do dono em 2026-12-22 (issue #35). Vale **só** para arquivos estáticos em
`src/santobot/web/static/vendor/`, nunca para dependências Python:

- **OFL-1.1** para arquivos de fonte (hoje: Inter).
- **ISC** para conjuntos de ícones em SVG (hoje: Lucide).

Cada arquivo dessa pasta precisa do texto da sua licença ao lado, em `<nome>.LICENSE`.
`python scripts/check_licenses.py --assets src/santobot/web/static/vendor` confere, e o CI
roda essa checagem.

### Exceção condicionada: binário de terceiros para controle de tela

Decisão do dono em 2026-12-22 (issue #51). Um binário de terceiros para controle de
computador (o candidato é o `cua-driver`) pode ser adotado **somente se** a avaliação da
issue #64 confirmar, com evidência registrada em `docs/`:

- licença **MIT, BSD ou Apache-2.0** para o binário e para tudo o que ele embute;
- procedência verificável, com **versão e SHA-256 fixados por plataforma** e conferidos antes
  de executar;
- que o SantoBot fica **entre** o agente e o binário: o agente chama as ferramentas do
  SantoBot, o motor de permissões decide, e só então o binário é chamado. O binário nunca é
  entregue direto ao Devin;
- o que ele acessa de rede e o que guarda em disco.

Enquanto a #64 não fechar com esse resultado, a exceção não vale e nenhum binário externo
entra. Se a avaliação reprovar, o caminho é estender os backends próprios.

### Exemplo real

O `pyautogui` foi rejeitado: depende de `MouseInfo` e `PyMsgBox`, que se declaram
GPLv3+. No lugar usamos APIs nativas: Quartz via `pyobjc` no macOS e `pywinauto`
no Windows.

## Sem redistribuir Devin nem navegadores

- O Devin CLI não é empacotado nem redistribuído.
- Navegadores também não. O Playwright controla o Edge/Chrome já instalado;
  **nunca baixar o Chromium** (não rodar `playwright install`).

## Regras para quem contribui

1. Declare a procedência de tudo que você não escreveu (origem e licença).
2. Código assistido por IA é aceito, desde que cumpra as mesmas regras. Quem abre
   o PR responde pelo conteúdo.
3. Não use como referência o código de outro produto de workspace de agentes.
4. Na dúvida, pergunte **antes** do commit.

## Como adicionar uma dependência

1. Confirme que ela é necessária (a biblioteca padrão não resolve).
2. Verifique a licença dela e das transitivas, em todas as plataformas suportadas.
3. Adicione em `pyproject.toml`.
4. Rode a checagem localmente, em um ambiente virtual só com o que é distribuído:

```bash
pip install ".[browser,computer]" pip-licenses
pip-licenses -s --from=mixed --format=json > licenses.json
python scripts/check_licenses.py licenses.json --ignore santobot
```

5. Abra o PR. O CI repete a checagem nas três plataformas; só entra se passar.
