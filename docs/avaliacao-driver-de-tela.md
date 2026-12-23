# Avaliação do driver de tela de terceiros (`cua-driver`)

**Recomendação: plano B** — estender os backends próprios; não depender do `cua-driver` agora.
Ele tem licença MIT e dá para o SantoBot ficar no meio, mas os binários embutem MPL-2.0,
LGPL, OFL, ISC e outras que o `CLEANROOM.md` recusa, e trazem muito mais superfície do que usamos.

Os três motivos:

1. **Licença.** Falha no critério da issue #64 ("o binário e tudo o que ele embute são
   MIT/BSD/Apache"). E a checagem do CI não veria: o pacote se declara só MIT.
2. **Superfície e controle.** O pip instala um executável que um agente com shell pode chamar
   direto, com clipboard, arquivos, navegador e scripts, fora das regras `App(…)`.
3. **Ritmo.** Versões 0.x, 65 releases estáveis em 30 dias, telemetria ligada por padrão, para
   substituir quatro operações que já temos em macOS e Windows.

Só análise de fontes em 2026-12-22: **nada foi baixado, instalado nem executado**. Salvo
indicação, os caminhos são de `trycua/cua@cua-driver-rs-v0.84.1` (commit `7146d0d8`).
"(inferência)" marca conclusão minha, não afirmação da fonte.
`DOCS/` = `docs/content/docs/cua-driver/`; `SRC/` = `libs/cua-driver/rust/crates/`.

## 1. Identidade

| Item | Resposta | Fonte |
|------|----------|-------|
| Repositório | [`trycua/cua`](https://github.com/trycua/cua), monorepo | `gh repo view` |
| Componente | `libs/cua-driver`; binário `cua-driver`, SDK Python `cua-driver` | `SRC/cua-driver/Cargo.toml`, `libs/cua-driver/python/pyproject.toml` |
| Linguagem | Rust, com bindings Python e TypeScript | `libs/cua-driver/rust/Cargo.toml` |
| Mantenedor | Cua AI, Inc.; organização `trycua` (não verificada no GitHub) | `LICENSE.md`, `gh api orgs/trycua` |
| Último release | `cua-driver-rs-v0.84.1`, 2026-12-22 | [releases](https://github.com/trycua/cua/releases) |
| Cadência | 244 releases estáveis desde 2026-05-14 (sem contar nightlies); 65 desde 2026-11-22 | `gh api repos/trycua/cua/releases` |
| Build | Aberto: GitHub Actions compila do repositório. Segredos de assinatura são privados | `.github/workflows/cd-rust-cua-driver.yml` |

## 2. Licença

**O código do projeto é MIT** (`LICENSE.md`, `libs/cua-driver/rust/Cargo.toml`). Partes do
monorepo são FSL-1.1-MIT, mas o Cua Driver está listado como MIT (`legal/LICENSING.md`).

**O binário não é só MIT/BSD/Apache.** O próprio projeto declara
(`libs/cua-driver/rust/THIRD_PARTY_NOTICES.md`):

| Licença | O quê | Onde |
|---------|-------|------|
| MPL-2.0 | `uniffi`, `uniffi_core`, `uniffi_pipeline` 0.31.0, ligados estaticamente | todas as plataformas |
| MPL-2.0 | `option-ext` 0.2.0 | Linux |
| MPL-2.0 | runtime Node modificado (não entra no uso por Python) | pacote TypeScript |
| LGPL-2.1-or-later | protocolo `keystate.xml` do KDE, com bindings gerados no build | binários Linux |
| OFL-1.1 | fonte Inter embutida no cursor do agente | binários |

O `Cargo.lock` mostra ainda (licença declarada no crates.io):

| Licença | Crates |
|---------|--------|
| ISC | `libloading` 0.8.9, `rustls-webpki` 0.103.16, `untrusted` 0.9.0 |
| Apache-2.0 **e** ISC | `ring` 0.17.14 |
| MPL-2.0 (build/macros) | `uniffi_bindgen`, `uniffi_internal_macros`, `uniffi_macros`, `uniffi_meta`, `uniffi_udl` |
| Unicode-3.0 | 18 crates ICU e afins (`icu_*`, `zerovec*`, `yoke*`, `zerofrom*`, `litemap`, `tinystr`, …) |
| (MIT ou Apache-2.0) **e** Unicode-3.0 | `unicode-ident` |
| BSL-1.0 | `clipboard-win`, `error-code`, `windows-win` |
| Zlib | `foldhash` (0.1.5 e 0.2.0), `zlib-rs` |
| CDLA-Permissive-2.0 | `webpki-roots` |
| MIT-0 | `borrow-or-share` |

**Alcance da checagem.** 572 crates externos: fecho de `cua-driver` + `cua-driver-uia`, união das
três plataformas, incluindo dependências de build (superestima o que é ligado). Os demais
declaram MIT, Apache-2.0, BSD ou 0BSD como opção suficiente. Não li o texto de licença de cada
crate, nem código C embutido em crates, bibliotecas do sistema ou pacotes npm.

**Termos adicionais.**

- Marca: "Cua" e "Cua Driver" são marcas; referir é permitido, nomear produto ou fork não
  (`legal/TRADEMARKS.md`).
- Extensão opcional `cua-perception`: detector **AGPL-3.0-only**. Não vem instalada, mas a
  ferramenta `install_extension` instala (`DOCS/concepts/how-cua-driver-works.mdx`).
- Telemetria remete à [política de privacidade](https://cua.ai/privacy-policy) (não avaliada).

**Atenção para o CI.** O wheel declara `license = MIT` e `dependencies = []`
(`libs/cua-driver/python/pyproject.toml`). O `scripts/check_licenses.py` aprovaria o pacote sem
ver o que está compilado dentro (inferência).

## 3. Procedência

Releases no GitHub (imutáveis) e wheels/npm. Alvos:

| SO | Arquiteturas | Assinatura |
|----|--------------|------------|
| macOS (wheel: 13+) | arm64, x86_64, universal | Developer ID + notarização, Team ID `YCK386LBJ7` |
| Windows | x86_64, arm64 | Authenticode (Azure Artifact Signing) |
| Linux (glibc 2.31+) | x86_64, arm64 | nenhuma assinatura de código |

Fontes: assets do release, `.github/workflows/cd-rust-cua-driver.yml`,
`.github/workflows/cua-driver-release-signatures.yml` (verifica as assinaturas antes de publicar).

- **Checksums:** `SHA256SUMS` e `checksums.txt`; a API do GitHub dá o `digest` de cada asset.
- **Atestado:** cada asset tem um bundle Sigstore/cosign (`*.sigstore.json`) emitido ao
  workflow na tag. Consulta de *artifact attestation* do GitHub para um asset: 404.
- **Como fixar:** `cua-driver==X.Y.Z` com `--require-hashes`, um hash por wheel
  (`macosx_13_0_{arm64,x86_64}`, `manylinux_2_31_{x86_64,aarch64}`, `win_{amd64,arm64}`). O
  script do wheel confere o SHA-256 do binário baixado (`libs/cua-driver/python/build_wheel.py`).
  Não comparei os hashes do PyPI com os do GitHub.
- O instalador oficial é `curl … | bash` / `irm … | iex`; não usar.

## 4. Superfície

Cada ferramenta existe no MCP e na linha de comando (`DOCS/reference/mcp-tools/index.mdx`).
"Além" = alcança mais que a tela.

| Grupo | Ferramentas | Recebe → devolve | Além |
|-------|-------------|------------------|------|
| Captura | `get_desktop_state`, `zoom` | – / região → PNG ou JPEG | grava arquivo (`screenshot_out_file`) |
| Árvore de acessibilidade | `get_window_state`, `verify_state`, `parse_visual_regions` | `pid`, `window_id` → elementos + imagem | grava arquivo |
| Tela | `get_screen_size`, `get_cursor_position` | – → números | – |
| Clique | `click`, `double_click`, `right_click` | elemento ou x,y; botão; modificadores → efeito (`confirmed`, `unverifiable`, …) | grava imagem (`debug_image_out`) |
| Ponteiro | `drag`, `scroll`, `move_cursor`; Linux: `mouse_*` | coordenadas, direção, quantidade → efeito | – |
| Teclado | `type_text`, `press_key`, `hotkey`, `set_value` | texto / tecla / acorde → efeito | macOS: Apple Events ao salvar |
| Apps e janelas | `list_apps`, `list_windows`, `launch_app`, `bring_to_front`, `set_window_frame`, `invoke_menu`, `agent_display` | app/janela → listas com `pid`, título, limites, `z_index` | apps instalados; `launch_app` aceita argumentos e URLs |
| Processo | `kill_app` | `pid` → resultado | **mata processo** |
| Clipboard | `clipboard_read`, `clipboard_write` | texto, imagem ou arquivo | **clipboard, arquivos** |
| Lote | `run_steps`, `run_script` | até 64 passos / JavaScript → log | **executa script** (sandbox sem fs/rede) |
| Navegador | `page`, `get_browser_state`, `browser_*` | aba, ref, URL → estado | **navegador (CDP), rede, upload, download** |
| Gravação | `start_recording`, `stop_recording`, `get_recording_state` | diretório → capturas e ações | **arquivos** |
| Manutenção | `get_config`, `set_config`, `check_permissions`, `health_report`, `check_for_update`, `install_extension`, `get_guide` | vários | **rede, instala componente** |
| Sessão e cursor | `*_session`, `*_agent_cursor_*` | rótulo / estilo → estado | – |

## 5. Ponto de controle

**Sim, o SantoBot consegue ficar no meio.** Nada obriga a entregar o MCP ao Devin.

| Interface | Python consegue? | Quem mais alcança |
|-----------|------------------|-------------------|
| SDK no processo (`create(embedded=True)`) | sim | ninguém; sem socket |
| *Private worker* (`create_private_worker`): filho por pipes, sem listener | sim | ninguém pelos pipes |
| MCP stdio (`cua-driver mcp --direct`) como filho | sim, com cliente MCP | ninguém pelos pipes |
| Daemon `serve` + socket/named pipe | sim (`connect`) | **qualquer processo do mesmo usuário** |
| CLI `cua-driver <ferramenta> '<json>'` | sim, subprocesso | quem tiver shell |

Fontes: `DOCS/guides/use-the-sdk.mdx`, `DOCS/concepts/how-cua-driver-works.mdx`. No macOS,
`create()` sem `embedded=True` **abre o daemon** `CuaDriver.app`; o mesmo vale para
`cua-driver mcp` sem `--direct`.

**O que protege o daemon.** Unix: socket `0600` e checagem de UID do par; Windows: DACL só para
o SID do usuário (`SRC/cua-driver/src/serve.rs`). Não há token: o shell de um agente roda como o
mesmo usuário e passa. O modo padrão `standard` permite observar, clicar e digitar sem pedir
(`DOCS/guides/permissions.mdx`). HTTP fica desligado, salvo com porta e token.

**Mesmo sem daemon**, o wheel cria o comando `cua-driver` no venv (`pyproject.toml`,
`[project.scripts]`), e o CLI executa as ferramentas sozinho. Um agente com shell ganha uma
ferramenta pronta para agir na tela sem passar pelo gate (inferência; hoje ele já pode tentar
por scripts do SO, contido só pelas regras `Exec`).

**Mapeamento sobre o `InputBackend`** (`DOCS/reference/mcp-tools/`):

| Método | No driver | Encaixe |
|--------|-----------|---------|
| `frontmost_app` | `list_apps` (`active`, `bundle_id`; macOS) ou `list_windows` (maior `z_index`) | parcial: não há chamada única; no Windows, obter o nome do exe fica por nossa conta |
| `accessibility_granted` | `check_permissions` | sim |
| `screen_size` | `get_screen_size` (macOS: pontos + escala; Windows: pixels físicos) | sim |
| `click` | `click`, alvo `desktop`, `button`, `count=2` | sim, mas coordenadas são as da captura **dele** |
| `type_text` | `type_text`, `scope=desktop` | sim |
| `press_key` | `press_key` / `hotkey`, `scope=desktop` | parcial: nomes diferem (`return`); doc cita letra ou dígito, não pontuação |
| `window_owner_at` | **não existe** | refazer com `list_windows` (limites, camada, `z_index`) |
| `is_system_shortcut` | **não existe** | continua no SantoBot |
| captura (`capture.py`) | `get_desktop_state` | sim; refaz o mapa de escala |

O gate, a aprovação por app e a trava de 5 s continuam valendo **para chamadas `santo_screen_*`**,
porque vivem no `ComputerController`. A entrega em segundo plano por `pid` (o diferencial do
driver) contradiz a regra "só age no app em primeiro plano"; usaríamos só o escopo `desktop`.

## 6. Rede e dados

| O quê | Padrão | Como desligar |
|-------|--------|---------------|
| Telemetria para PostHog (`eu.i.posthog.com`): versão, SO, nomes de ferramentas, durações; sem texto digitado nem capturas | **ligada** | `DO_NOT_TRACK=1`, `CUA_DRIVER_RS_TELEMETRY_ENABLED=false`, `CUA_TELEMETRY=0`, `cua-driver telemetry disable` |
| Checagem de versão (GitHub) em `mcp`, `serve`, `doctor` | ligada | `CUA_DRIVER_RS_UPDATE_CHECK=false`, `config set update_check_enabled false` |
| `update --apply`, `skills install`, `install_extension`, `browser_*` | sob demanda | manifesto/política que não liste as ferramentas |
| API de modelo | nenhuma no driver; percepção roda local | – |

Fontes: `SRC/cua-driver/src/{telemetry,version_check}.rs`, `DOCS/guides/operate.mdx`.

- **Disco:** `~/.cua-driver/` (config, ID de instalação, cache de versão); socket em
  `~/Library/Caches/cua-driver/` ou `~/.cache/cua-driver/`.
- **Capturas e histórico:** só com `start_recording` (por turno: argumentos, capturas antes e
  depois, árvore; vídeo opcional). Não há chave para proibir a ferramenta; bloquear por política
  (`CUA_DRIVER_POLICY_FILE`).
- **Private worker:** o ambiente é limpo e só passa uma lista fixa, que inclui
  `CUA_DRIVER_RS_TELEMETRY_ENABLED` e `…UPDATE_CHECK`, **não** `DO_NOT_TRACK`
  (`SRC/cua-driver-sdk/src/{worker,embedded}.rs`).
- O crate do SDK não depende do cliente HTTP da telemetria (`SRC/cua-driver-sdk/Cargo.toml`);
  que o modo embutido não envie nada é inferência.

## 7. Permissões do sistema

- **macOS:** Acessibilidade e Gravação de Tela.
- **Windows:** UI Automation e mensagens de janela. Não injeta em app de integridade maior
  (elevado); daemon precisa estar na sessão interativa, não na Sessão 0
  (`DOCS/concepts/platform-support.mdx`).
- **Linux:** não há permissão tipo TCC; depende de AT-SPI, X11 ou dos portais/compositor.

**A quem o macOS atribui** (`DOCS/reference/cli/serve-and-configure.mdx`, `use-the-sdk.mdx`):

- Daemon aberto por LaunchServices: ao próprio `CuaDriver.app` (`com.trycua.driver`).
- Daemon iniciado dentro da árvore de outro app: ao app responsável por essa árvore.
- SDK embutido / `mcp --direct`: ao processo hospedeiro.

Como filho do `santobot serve`, valeria o processo responsável pelo SantoBot (Terminal, ou o
Python sob launchd) — inferência; qual entrada aparece nos Ajustes só testando
(ver [#4802](https://github.com/trycua/cua/issues/4802)).

## 8. Linux

| Ambiente | Estado declarado | Limites |
|----------|------------------|---------|
| X11/Xorg | suportado | apps que rejeitam evento sintético em segundo plano recusam |
| Sway (wlroots) | com limites | sem entrada crua em segundo plano |
| niri | com limites | 25.08+; sem entrada em segundo plano |
| GNOME/Mutter | com limites | exige helper de Shell e reiniciar o Shell |
| KDE/KWin | experimental | entrada crua só em primeiro plano, com helper |
| Hyprland/Omarchy | experimental | plugin opcional compilado para o compositor |
| XWayland | com limites | só para janelas X11 reais |

Wayland nativo é opcional (`CUA_DRIVER_RS_ENABLE_WAYLAND=1`). "Suportado" = provado nos testes
do projeto (`DOCS/concepts/platform-support.mdx`); os releases chamam o Linux de *preview*.

## 9. Riscos

- **Maturidade:** 0.x; 32 correções só na 0.84.1.
- **Bus factor:** nos últimos 30 dias, em `libs/cua-driver`, os commits concentram-se em duas
  pessoas e um bot (`gh api …/commits?path=libs/cua-driver`).
- **Segurança:** há canal privado e prazos (`.github/SECURITY.md`); só a versão atual recebe
  correção. Advisory do driver:
  [GHSA-f42q-9h29-hw57](https://github.com/trycua/cua/security/advisories/GHSA-f42q-9h29-hw57)
  (Windows, permissão por `bundle_id` liberava exe homônimo; corrigido na 0.37.0).
- **Issues abertas que pesam** (lidas como relatos, não reproduzidas):

| Issue | Relato |
|-------|--------|
| [#9192](https://github.com/trycua/cua/issues/9192) | macOS: ação em segundo plano desfaz troca de app feita pelo usuário; digitação pode cair na janela errada |
| [#4327](https://github.com/trycua/cua/issues/4327) | Windows: resolver app por nome manda entrada para outra janela |
| [#8102](https://github.com/trycua/cua/issues/8102) | Windows (v0.6.8): instalador cria tarefa elevada com exe sem assinatura; suspeita de banimento por anti-cheat |
| [#3985](https://github.com/trycua/cua/issues/3985) | GNOME: captura derruba o compositor |
| [#2298](https://github.com/trycua/cua/issues/2298) | Windows 10: daemon morre com violação de acesso |

## Plano B

1. Manter `macos.py`, `windows.py` e `capture.py`; acrescentar rolagem e arrasto quando houver
   pedido, com o mesmo gate.
2. Linux (se for prioridade): backend X11 próprio, com dependências checadas pelo
   `CLEANROOM.md`; Wayland fica declarado como não suportado. Bibliotecas não avaliadas aqui.
3. Árvore de acessibilidade, se necessária: APIs nativas, em issue própria.

**Reavaliar** se o projeto precisar de Linux Wayland ou árvore de acessibilidade em três SOs.
Isso exigiria o dono abrir exceção para MPL, LGPL, OFL, ISC e as demais da seção 2, e então:
*private worker* (nunca daemon nem MCP entregue ao agente), versão e hashes fixados,
telemetria e update check desligados, manifesto só com captura e entrada, sem extensões.

## Não verificado

Só executando (em máquina descartável):

- [ ] A quem o macOS atribui as permissões com `santobot serve` iniciado pelo Terminal e por launchd.
- [ ] Tráfego de rede no SDK embutido e no *private worker*, com e sem as variáveis.
- [ ] Se *private worker* ou SDK criam socket, processo extra ou arquivos em disco.
- [ ] Coordenadas da captura em Retina, escala do Windows e vários monitores.
- [ ] `press_key`/`hotkey` com pontuação e layout não americano; texto com acentos.
- [ ] Comportamento em janela elevada no Windows e o papel do `cua-driver-uia.exe`.
- [ ] Assinatura, notarização e Sigstore dos arquivos realmente baixados; binário dentro do wheel.
- [ ] Hashes do PyPI contra os do release.
- [ ] Se o build é reprodutível.
- [ ] Se um agente com shell aciona o `cua-driver` do venv com as permissões herdadas.
