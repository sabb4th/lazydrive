# lazydrive

CLI e TUI leve (estilo `lazygit` / `lazydocker`) em Python puro para conectar o **Google Drive** ao gerenciador de arquivos **Strata** e automatizar backups incrementais usando `rclone` por baixo dos panos.

- **Zero dependências Python externas** — apenas biblioteca padrão (`curses`, `tomllib`, `subprocess`, `json`, `concurrent.futures`).
- **Montagem FUSE leve** — arquivos ficam na nuvem (`--vfs-cache-mode writes`, cache limitado a `1G` / `1h`), com integração automática aos favoritos do **Strata** (`~/.config/gtk-3.0/bookmarks`).
- **Backups incrementais seguros** — compara hash/tamanho/data, suporta modo `copy` (não apaga nada no Drive) ou `sync` com histórico em `_historico/`, além de timers `systemd --user`.
- **TUI responsiva** — refresh em duas etapas sem travar a interface, streaming de logs ao vivo com cancelamento (`x`), input UTF-8 com autocompletar de pastas (`Tab`) e barra de quota do Drive.

```text
 lazydrive v0.1.0 │ ● Pronto. Pressione '?' para ajuda.
╭─ [1] Status & Mount ──────────╮╭─ [5] Detalhes ────────────────────────────────────╮
│ rclone: OK | auth: OK         ││ Conexão & Montagem Strata                         │
│ Drive : MONTADO               ││ rclone      : rclone v1.75.2                      │
│ Pasta : ~/GoogleDrive         ││ Remote      : gdrive                              │
│ Strata: favorito OK | VFS: 0B ││ Client ID   : próprio (rápido)                    │
╰───────────────────────────────╯│ Ponto local : /home/user/GoogleDrive              │
╭─ [2] Backups (1) ─────────────╮│ VFS cache   : writes (máx 1G, 1h)                 │
│ Documents [copy] (OK)         ││ Espaço Drive: [████░░░░░░░░░░░░] 20.0%            │
╰───────────────────────────────╯│                                                   │
╭─ [3] Drive / ─────────────────╮│                                                   │
│ [D] Backups                   ││                                                   │
╰───────────────────────────────╯│                                                   │
╭─ [4] Agenda & Histórico ──────╮│                                                   │
│ Timer: daily (ativo)          ││                                                   │
╰───────────────────────────────╯╰───────────────────────────────────────────────────╯
 [1-5]Painel [m]Montar [u]Desmontar [o]Strata [a]Add [b]Backup [r]RunAll [s]Agendar
```

---

## Pré-requisitos e Instalação

Instale o `rclone` e o `fuse3` (no Arch/Omarchy):

```bash
sudo pacman -S rclone fuse3
```

Clone o repositório e crie o link simbólico no seu `PATH`:

```bash
git clone https://github.com/sabb4th/lazydrive.git ~/Documents/lazydrive
chmod +x ~/Documents/lazydrive/bin/lazydrive
ln -sf ~/Documents/lazydrive/bin/lazydrive ~/.local/bin/lazydrive
```

*(Opcional)* Instalar via `pip`:

```bash
pip install --user ~/Documents/lazydrive
```

---

## Início Rápido

```bash
lazydrive auth      # Faz login OAuth2 no Google Drive
lazydrive mount     # Monta em ~/GoogleDrive e fixa nos favoritos do Strata
lazydrive           # Abre a TUI estilo lazygit
```

---

## Comandos CLI

```bash
lazydrive                              # Abre a TUI (padrão)
lazydrive auth                         # Login OAuth2 no Google Drive
lazydrive auth --force --client-id ID --client-secret SECRET
lazydrive mount                        # Monta em ~/GoogleDrive (pronto no Strata)
lazydrive mount --enable-autostart     # Ativa montagem automática no login (systemd --user)
lazydrive mount --disable-autostart    # Desativa montagem automática
lazydrive umount [--lazy]              # Desmonta com segurança
lazydrive open                         # Abre ~/GoogleDrive direto no Strata
lazydrive status [--json] [--quota]    # Mostra montagem, cache VFS, client_id e último backup
lazydrive doctor                       # Verifica dependências, client_id e saúde da integração

lazydrive backup ~/Documentos          # Faz backup imediato para Drive:/Backups/Documentos
lazydrive backup add ~/Projetos        # Salva a pasta na lista de backups recorrentes
lazydrive backup list                  # Lista pastas cadastradas
lazydrive backup remove Projetos       # Remove pasta da lista
lazydrive backup run [--dry-run]       # Roda o backup de todas as pastas cadastradas
lazydrive backup schedule daily        # Ativa timer systemd (daily | hourly | weekly | off)
```

---

## Atalhos na TUI

| Tecla | Ação |
|---|---|
| `1`–`5` / `Tab` / `Shift+Tab` | Alternar entre painéis |
| `j` / `k` / `↑` / `↓` / `g` / `G` | Navegar na lista ou rolar logs |
| `Enter` / `→` / `Backspace` / `←` | Navegar pastas remotas no painel `[3] Drive` |
| `m` / `u` / `o` | Montar / Desmontar / Abrir pasta no Strata |
| `t` | Ativar/desativar automontagem no login |
| `a` / `d` / `M` | Adicionar pasta / Remover / Alternar `copy` ↔ `sync` |
| `b` / `D` / `r` | Backup selecionado / Dry-run / Rodar todos |
| `B` | Backup imediato de qualquer pasta (com `Tab` autocomplete) |
| `s` / `c` | Agendamento `systemd` / Conectar OAuth (`auth`) |
| `L` / `R` / `x` | Alternar Logs / Atualizar / Cancelar operação |
| `?` / `q` | Ajuda / Sair (cancela tarefa ativa com segurança) |

---

## Por que o backup pode demorar e como acelerar (5x–10x)

Se o seu backup estiver lento mesmo para pastas pequenas (ex: centenas de arquivos de texto/código), há **3 causas principais**:

1. **`client_id` compartilhado do rclone (principal gargalo):**
   Por padrão, quando você roda `rclone config` sem informar um `client_id` próprio, o Google Drive aplica *rate limit* severo (erros 403/429 com espera exponencial entre requisições) porque milhares de usuários dividem a mesma cota — além disso, o `client_id` compartilhado está sendo descontinuado em 2026.
   - **Como resolver (leva ~3 min e é gratuito):**
     1. Acesse o [Google Cloud Console](https://console.cloud.google.com/), crie um projeto e ative a **Google Drive API**.
     2. Em **APIs e Serviços → Tela de permissão OAuth**, configure como *Externo* e adicione seu e-mail em *Usuários de teste*.
     3. Em **Credenciais → Criar credenciais → ID do cliente OAuth** (tipo *App para computador / Desktop*), copie o `Client ID` e o `Client Secret`.
     4. Reautentique no `lazydrive`:
        ```bash
        lazydrive auth --force --client-id SEU_CLIENT_ID --client-secret SEU_SECRET
        ```
   - Você pode conferir se está usando `client_id` próprio rodando `lazydrive doctor`.

2. **Muitos arquivos pequenos vs. poucos arquivos grandes:**
   A API do Google Drive exige pelo menos 1–2 chamadas HTTP por arquivo criado/verificado (diferente de um `rsync` local). Pastas com muitos arquivos pequenos (`.git/`, `node_modules/`, `.venv/`, `target/`, caches) multiplicam a latência. O `lazydrive` já exclui essas pastas por padrão em `~/.config/lazydrive/config.toml`.

3. **Ajuste de concorrência e chunks:**
   O `lazydrive` já aplica flags otimizadas para Google Drive (`--transfers 8`, `--checkers 16`, `--drive-chunk-size 64M`, `--drive-upload-cutoff 16M`, `--drive-pacer-min-sleep 10ms`, `--drive-pacer-burst 200`, `--use-mmap`, `--fast-list`), todas configuráveis em `~/.config/lazydrive/config.toml`.

---

## Integração com o Strata e `systemd --user`

- **Strata:** Ao montar, o `lazydrive` adiciona `file:///home/<usuario>/GoogleDrive Google Drive` em `~/.config/gtk-3.0/bookmarks` de forma idempotente.
- **Systemd:**
  - `lazydrive-backup.timer` / `lazydrive-backup.service` para backups agendados (`hourly`, `daily`, `weekly`).
  - `lazydrive-mount.service` para montagem automática no login (`lazydrive mount --enable-autostart` ou tecla `t` na TUI).

---

## Testes

```bash
python3 -m unittest discover -s tests -v
```

## Licença

[MIT](LICENSE)
